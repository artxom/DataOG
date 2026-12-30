//! Pure-Rust PostgreSQL v3.0 & Huawei GaussDB(DWS) / openGauss Wire Protocol Client.
//!
//! Features:
//! - Dual-stack TLS negotiation (`native-tls` Schannel/SecureTransport/OpenSSL + `rustls` fallback)
//!   with full `libpq` `sslmode` state machine (`disable` / `allow` / `prefer` / `require` / `verify-ca` / `verify-full`)
//!   and RFC 6066 IP-SNI suppression for maximum Huawei GaussDB(DWS) & enterprise PostgreSQL compatibility
//! - Multi-host CN HA failover (`host1,host2`) + full IPv4/IPv6 DNS traversal + TCP Keepalive
//! - Complete authentication matrix:
//!   OK(0), Cleartext(3), MD5(5), PG SASL SCRAM-SHA-256 & SCRAM-SHA-256-PLUS (`tls-server-end-point`),
//!   GaussDB/openGauss AUTH_REQ_SHA256(10) [plain/md5/sha256/sm3], AUTH_REQ_MD5SHA256(11), and AUTH_REQ_SM3(13)
//! - BackendKeyData capture + sub-second out-of-band CancelRequest for force_abort
//! - Zero-parse COPY (...) TO STDOUT raw streaming + automatic fallback to streaming SELECT
//! - Persistent streaming COPY ... FROM STDIN writer with multi-MB commit windows (ideal for DWS column-store CUs)

use crate::masking::write_pg_csv_row;
use crate::protocol::{CancelCoordinator, EndpointConfig};
use crate::sm3::{hmac_sm3, pbkdf2_hmac_sm3, sm3_digest};
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use hmac::{Hmac, Mac};
use md5::Md5;
use native_tls::{Protocol as NativeTlsProtocol, TlsConnector as NativeTlsConnector, TlsStream as NativeTlsStream};
use pbkdf2::pbkdf2_hmac;
use rand::RngCore;
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::{ClientConfig, ClientConnection, DigitallySignedStruct, Error as TlsError, SignatureScheme, StreamOwned};
use sha1::Sha1;
use sha2::{Digest, Sha256, Sha384, Sha512};
use socket2::{SockRef, TcpKeepalive};
use std::io::{self, BufReader, BufWriter, Read, Write};
use std::net::{IpAddr, Shutdown, SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::{Arc, Mutex};
use std::time::Duration;

type HmacSha256 = Hmac<Sha256>;

const IO_BUF_CAP: usize = 512 * 1024;
const COPY_FRAME_SIZE: usize = 256 * 1024;
const PG_PROTOCOL_3_0: u32 = 196_608;
const OPENGAUSS_PROTOCOL_3_51: u32 = 196_659;

#[derive(Debug)]
struct NoVerifyCert {
    captured_leaf_der: Arc<Mutex<Option<Vec<u8>>>>,
}

impl NoVerifyCert {
    fn new(captured_leaf_der: Arc<Mutex<Option<Vec<u8>>>>) -> Self {
        Self { captured_leaf_der }
    }
}

impl ServerCertVerifier for NoVerifyCert {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        _now: UnixTime,
    ) -> Result<ServerCertVerified, TlsError> {
        if let Ok(mut slot) = self.captured_leaf_der.lock() {
            *slot = Some(end_entity.as_ref().to_vec());
        }
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        _message: &[u8],
        _cert: &CertificateDer<'_>,
        _dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, TlsError> {
        Ok(HandshakeSignatureValid::assertion())
    }

    fn verify_tls13_signature(
        &self,
        _message: &[u8],
        _cert: &CertificateDer<'_>,
        _dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, TlsError> {
        Ok(HandshakeSignatureValid::assertion())
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        vec![
            SignatureScheme::RSA_PKCS1_SHA256,
            SignatureScheme::RSA_PKCS1_SHA384,
            SignatureScheme::RSA_PKCS1_SHA512,
            SignatureScheme::ECDSA_NISTP256_SHA256,
            SignatureScheme::ECDSA_NISTP384_SHA384,
            SignatureScheme::ECDSA_NISTP521_SHA512,
            SignatureScheme::RSA_PSS_SHA256,
            SignatureScheme::RSA_PSS_SHA384,
            SignatureScheme::RSA_PSS_SHA512,
            SignatureScheme::ED25519,
            SignatureScheme::RSA_PKCS1_SHA1,
            SignatureScheme::ECDSA_SHA1_Legacy,
        ]
    }
}

enum PgTransport {
    Plain(TcpStream),
    NativeTls(Box<NativeTlsStream<TcpStream>>),
    Rustls(Box<StreamOwned<ClientConnection, TcpStream>>),
}

impl PgTransport {
    fn tcp_ref(&self) -> &TcpStream {
        match self {
            PgTransport::Plain(s) => s,
            PgTransport::NativeTls(s) => s.get_ref(),
            PgTransport::Rustls(s) => s.get_ref(),
        }
    }
}

impl Read for PgTransport {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        match self {
            PgTransport::Plain(s) => s.read(buf),
            PgTransport::NativeTls(s) => s.read(buf),
            PgTransport::Rustls(s) => s.read(buf),
        }
    }
}

impl Write for PgTransport {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        match self {
            PgTransport::Plain(s) => s.write(buf),
            PgTransport::NativeTls(s) => s.write(buf),
            PgTransport::Rustls(s) => s.write(buf),
        }
    }

    fn flush(&mut self) -> io::Result<()> {
        match self {
            PgTransport::Plain(s) => s.flush(),
            PgTransport::NativeTls(s) => s.flush(),
            PgTransport::Rustls(s) => s.flush(),
        }
    }
}

/// Separate read/write buffered stream wrapper over a single transport.
struct PgIo {
    transport: PgTransport,
    rbuf: Vec<u8>,
    rpos: usize,
    rlen: usize,
    wbuf: Vec<u8>,
}

impl PgIo {
    fn new(transport: PgTransport) -> Self {
        Self {
            transport,
            rbuf: vec![0u8; IO_BUF_CAP],
            rpos: 0,
            rlen: 0,
            wbuf: Vec::with_capacity(IO_BUF_CAP),
        }
    }

    fn read_exact_bytes(&mut self, mut dst: &mut [u8]) -> io::Result<()> {
        while !dst.is_empty() {
            if self.rpos < self.rlen {
                let avail = self.rlen - self.rpos;
                let take = avail.min(dst.len());
                dst[..take].copy_from_slice(&self.rbuf[self.rpos..self.rpos + take]);
                self.rpos += take;
                dst = &mut dst[take..];
            } else if dst.len() >= self.rbuf.len() {
                match self.transport.read(dst) {
                    Ok(0) => return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "PG 连接意外断开")),
                    Ok(n) => dst = &mut dst[n..],
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(e),
                }
            } else {
                match self.transport.read(&mut self.rbuf) {
                    Ok(0) => return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "PG 连接意外断开")),
                    Ok(n) => {
                        self.rpos = 0;
                        self.rlen = n;
                    }
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(e),
                }
            }
        }
        Ok(())
    }

    fn write_all_buffered(&mut self, data: &[u8]) -> io::Result<()> {
        if self.wbuf.len() + data.len() > IO_BUF_CAP {
            self.flush()?;
        }
        if data.len() >= IO_BUF_CAP {
            self.transport.write_all(data)
        } else {
            self.wbuf.extend_from_slice(data);
            Ok(())
        }
    }

    fn flush(&mut self) -> io::Result<()> {
        if !self.wbuf.is_empty() {
            self.transport.write_all(&self.wbuf)?;
            self.wbuf.clear();
        }
        self.transport.flush()
    }

    fn read_msg(&mut self, scratch: &mut Vec<u8>) -> io::Result<u8> {
        let mut hdr = [0u8; 5];
        self.read_exact_bytes(&mut hdr)?;
        let tag = hdr[0];
        let total_len = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
        if total_len < 4 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("非法 PG 协议消息长度: {}", total_len),
            ));
        }
        let body_len = total_len - 4;
        scratch.resize(body_len, 0);
        if body_len > 0 {
            self.read_exact_bytes(scratch)?;
        }
        Ok(tag)
    }

    fn write_msg(&mut self, tag: u8, payload: &[u8]) -> io::Result<()> {
        let len = (payload.len() + 4) as u32;
        let mut hdr = [0u8; 5];
        hdr[0] = tag;
        hdr[1..5].copy_from_slice(&len.to_be_bytes());
        self.write_all_buffered(&hdr)?;
        if !payload.is_empty() {
            self.write_all_buffered(payload)?;
        }
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CopyInOptions {
    pub delimiter: u8,
    pub quote: u8,
    pub null_str: String,
}

impl Default for CopyInOptions {
    fn default() -> Self {
        Self {
            delimiter: b',',
            quote: b'"',
            null_str: "\\N".to_string(),
        }
    }
}

fn format_pg_copy_char_literal(b: u8) -> String {
    match b {
        b'\t' => "E'\\t'".to_string(),
        b'\x01' => "E'\\x01'".to_string(),
        b'\'' => "''''".to_string(),
        b'\\' => "E'\\\\'".to_string(),
        0x20..=0x7E => format!("'{}'", b as char),
        other => format!("E'\\x{:02x}'", other),
    }
}

fn format_pg_copy_null_literal(null_str: &str) -> String {
    if null_str == "\\N" {
        "'\\N'".to_string()
    } else if null_str.is_empty() {
        "''".to_string()
    } else {
        format!("'{}'", null_str.replace('\'', "''"))
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CopyOutOptions {
    pub header: bool,
    pub delimiter: u8,
    pub quote: u8,
    pub escape: u8,
    pub null_str: String,
    pub encoding: String,
}

impl Default for CopyOutOptions {
    fn default() -> Self {
        Self {
            header: false,
            delimiter: b',',
            quote: b'"',
            escape: b'"',
            null_str: "\\N".to_string(),
            encoding: "UTF8".to_string(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct CopyOutResult {
    pub read_mode: &'static str,
    pub sql_used: String,
    pub command_rows: Option<u64>,
    pub discovered_headers: Vec<String>,
}

pub fn build_pg_copy_out_sqls(select_sql: &str, opts: &CopyOutOptions) -> Vec<String> {
    let clean_sql = select_sql.trim().trim_end_matches(';').trim();
    let hdr_bool = if opts.header { "true" } else { "false" };
    let hdr_kw = if opts.header { " HEADER" } else { "" };
    let delim_lit = format_pg_copy_char_literal(opts.delimiter);
    let quote_lit = format_pg_copy_char_literal(opts.quote);
    let eff_esc = if opts.escape != 0 { opts.escape } else { opts.quote };
    let esc_lit = format_pg_copy_char_literal(eff_esc);
    let null_lit = format_pg_copy_null_literal(&opts.null_str);
    let enc = if opts.encoding.trim().is_empty() {
        "UTF8".to_string()
    } else {
        opts.encoding.trim().replace('\'', "''")
    };
    vec![
        format!(
            "COPY ({}) TO STDOUT (FORMAT csv, HEADER {}, DELIMITER {}, NULL {}, QUOTE {}, ESCAPE {}, ENCODING '{}')",
            clean_sql, hdr_bool, delim_lit, null_lit, quote_lit, esc_lit, enc
        ),
        format!(
            "COPY ({}) TO STDOUT WITH (FORMAT csv, HEADER {}, DELIMITER {}, NULL {}, QUOTE {}, ESCAPE {})",
            clean_sql, hdr_bool, delim_lit, null_lit, quote_lit, esc_lit
        ),
        format!(
            "COPY ({}) TO STDOUT CSV{} DELIMITER {} NULL {} QUOTE {} ESCAPE {}",
            clean_sql, hdr_kw, delim_lit, null_lit, quote_lit, esc_lit
        ),
    ]
}

fn write_pg_copy_out_fallback_row(
    out: &mut Vec<u8>,
    cells: &[Option<&str>],
    opts: &CopyOutOptions,
) {
    let delim = opts.delimiter;
    let quote = opts.quote;
    let eff_esc = if opts.escape != 0 { opts.escape } else { quote };
    let null_bytes = opts.null_str.as_bytes();
    let num_cols = cells.len();

    for (idx, cell) in cells.iter().enumerate() {
        if idx > 0 {
            out.push(delim);
        }
        match cell {
            None => out.extend_from_slice(null_bytes),
            Some(s) => {
                let raw = s.as_bytes();
                let needs_quote = quote != 0
                    && ((num_cols == 1 && raw.is_empty())
                        || (!null_bytes.is_empty() && raw == null_bytes)
                        || raw
                            .iter()
                            .any(|&b| b == delim || b == quote || b == b'\n' || b == b'\r' || (eff_esc != quote && b == eff_esc)));
                if !needs_quote {
                    out.extend_from_slice(raw);
                } else {
                    out.push(quote);
                    for &b in raw {
                        if b == quote || (eff_esc != quote && b == eff_esc) {
                            out.push(eff_esc);
                        }
                        out.push(b);
                    }
                    out.push(quote);
                }
            }
        }
    }
    out.push(b'\n');
}

pub fn build_pg_copy_in_sqls(
    schema_name: &str,
    table_name: &str,
    target_cols: &[String],
    opts: &CopyInOptions,
) -> [String; 2] {
    let fq = qualify_pg_table(schema_name, table_name);
    let cols_sql = target_cols
        .iter()
        .map(|c| quote_pg_ident(c))
        .collect::<Vec<_>>()
        .join(", ");
    if opts.delimiter == b',' && opts.quote == b'"' && opts.null_str == "\\N" {
        return [
            format!("COPY {} ({}) FROM STDIN WITH (FORMAT csv, NULL '\\N')", fq, cols_sql),
            format!("COPY {} ({}) FROM STDIN CSV NULL '\\N'", fq, cols_sql),
        ];
    }
    let null_lit = format_pg_copy_null_literal(&opts.null_str);
    if opts.delimiter == b',' && opts.quote == b'"' {
        return [
            format!("COPY {} ({}) FROM STDIN WITH (FORMAT csv, NULL {})", fq, cols_sql, null_lit),
            format!("COPY {} ({}) FROM STDIN CSV NULL {}", fq, cols_sql, null_lit),
        ];
    }
    let delim_lit = format_pg_copy_char_literal(opts.delimiter);
    let quote_lit = format_pg_copy_char_literal(opts.quote);
    [
        format!(
            "COPY {} ({}) FROM STDIN WITH (FORMAT csv, DELIMITER {}, QUOTE {}, NULL {})",
            fq, cols_sql, delim_lit, quote_lit, null_lit
        ),
        format!(
            "COPY {} ({}) FROM STDIN CSV DELIMITER {} QUOTE {} NULL {}",
            fq, cols_sql, delim_lit, quote_lit, null_lit
        ),
    ]
}

#[derive(Debug, Clone)]
pub struct CancelHandle {
    pub host: String,
    pub port: u16,
    pub pid: i32,
    pub secret: i32,
}

impl CancelHandle {
    pub fn cancel_now(&self) {
        if self.pid == 0 && self.secret == 0 {
            return;
        }
        let addr = format!("{}:{}", self.host, self.port);
        let addrs: Vec<SocketAddr> = match addr.to_socket_addrs() {
            Ok(it) => order_socket_addrs(it.collect()),
            Err(_) => return,
        };
        for sock_addr in addrs {
            if let Ok(mut s) = TcpStream::connect_timeout(&sock_addr, Duration::from_secs(3)) {
                let _ = s.set_write_timeout(Some(Duration::from_secs(3)));
                let mut pkt = [0u8; 16];
                pkt[0..4].copy_from_slice(&16u32.to_be_bytes());
                pkt[4..8].copy_from_slice(&80877102u32.to_be_bytes()); // CancelRequest code
                pkt[8..12].copy_from_slice(&self.pid.to_be_bytes());
                pkt[12..16].copy_from_slice(&self.secret.to_be_bytes());
                let _ = s.write_all(&pkt);
                let _ = s.flush();
                break;
            }
        }
    }
}

pub struct PgConn {
    io: PgIo,
    raw_tcp: Option<TcpStream>,
    pub host: String,
    pub port: u16,
    #[allow(dead_code)]
    pub dialect: String,
    pub pid: i32,
    pub secret: i32,
    pub transport_used: String,
    pub auth_used: String,
    pub protocol_used: String,
    scratch: Vec<u8>,
}

struct NegotiatedTransport {
    transport: PgTransport,
    raw_clone: Option<TcpStream>,
    peer_cert_der: Option<Vec<u8>>,
    label: String,
}

fn configure_tcp_socket(tcp: &TcpStream, timeout: Duration) {
    let _ = tcp.set_nodelay(true);
    let _ = tcp.set_read_timeout(Some(timeout));
    let _ = tcp.set_write_timeout(Some(timeout));
    // Aggressive TCP Keepalive (15s idle / 5s probe interval) prevents enterprise firewalls,
    // NAT gateways, and cloud ELBs from silently dropping long-running 100M+ row COPY streams
    // during DWS WLM queueing, CU scan TTFB, or downstream backpressure windows.
    let ka = TcpKeepalive::new()
        .with_time(Duration::from_secs(15))
        .with_interval(Duration::from_secs(5));
    let sock_ref = SockRef::from(tcp);
    let _ = sock_ref.set_keepalive(true);
    let _ = sock_ref.set_tcp_keepalive(&ka);
}

fn order_socket_addrs(mut addrs: Vec<SocketAddr>) -> Vec<SocketAddr> {
    addrs.sort_by_key(|a| if a.is_ipv4() { 0u8 } else { 1u8 });
    addrs
}

/// Parse comma-separated `host[:port]` list (compatible with libpq & Huawei DWS multi-CN HA strings).
pub fn parse_host_port_candidates(raw_host: &str, default_port: u16) -> Vec<(String, u16)> {
    let mut out = Vec::new();
    for item in raw_host.split(',') {
        let s = item.trim();
        if s.is_empty() {
            continue;
        }
        if let Some(rest) = s.strip_prefix('[') {
            if let Some(end_bracket) = rest.find(']') {
                let h = rest[..end_bracket].trim().to_string();
                let tail = rest[end_bracket + 1..].trim();
                let p = tail
                    .strip_prefix(':')
                    .and_then(|ps| ps.parse::<u16>().ok())
                    .unwrap_or(default_port);
                if !h.is_empty() {
                    out.push((h, p));
                }
                continue;
            }
        }
        // Only split host:port when there is a single ':' (avoids splitting bare IPv6 literals)
        if s.matches(':').count() == 1 {
            if let Some((h, p_str)) = s.rsplit_once(':') {
                if let Ok(p) = p_str.trim().parse::<u16>() {
                    let hc = h.trim().to_string();
                    if !hc.is_empty() {
                        out.push((hc, p));
                        continue;
                    }
                }
            }
        }
        out.push((s.to_string(), default_port));
    }
    out
}

fn connect_tcp_any(host: &str, port: u16, timeout: Duration, dialect: &str) -> Result<(TcpStream, SocketAddr), String> {
    let addr_str = format!("{}:{}", host, port);
    let resolved: Vec<SocketAddr> = addr_str
        .to_socket_addrs()
        .map_err(|e| format!("解析地址 {} 失败: {}", addr_str, e))?
        .collect();
    let ordered = order_socket_addrs(resolved);
    if ordered.is_empty() {
        return Err(format!("无法解析地址 {}", addr_str));
    }
    let mut last_err = String::new();
    let per_addr_to = if ordered.len() > 1 {
        Duration::from_secs((timeout.as_secs() / ordered.len() as u64).max(5))
    } else {
        timeout
    };
    for sock_addr in ordered {
        match TcpStream::connect_timeout(&sock_addr, per_addr_to) {
            Ok(tcp) => {
                configure_tcp_socket(&tcp, timeout);
                return Ok((tcp, sock_addr));
            }
            Err(e) => {
                last_err = format!("连接 {} ({}) 失败: {}", dialect, sock_addr, e);
            }
        }
    }
    Err(if last_err.is_empty() {
        format!("连接 {} ({}) 失败", dialect, addr_str)
    } else {
        last_err
    })
}

fn is_pg_hba_ssl_mismatch(err: &str) -> bool {
    let low = err.to_lowercase();
    (low.contains("28000") || low.contains("pg_hba") || low.contains("ssl"))
        && (low.contains("pg_hba")
            || low.contains("ssl off")
            || low.contains("ssl on")
            || low.contains("ssl connection is required")
            || low.contains("no encryption"))
}

fn is_protocol_version_rejection(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("0a000")
        || low.contains("unsupported frontend protocol")
        || low.contains("invalid protocol version")
        || low.contains("protocol version")
}

fn is_startup_param_rejection(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("unrecognized configuration parameter")
        || low.contains("invalid value for parameter")
        || low.contains("client_encoding")
        || low.contains("application_name")
}

impl PgConn {
    pub fn connect(ep: &EndpointConfig, timeout_sec: u64, readonly: bool) -> Result<Self, String> {
        Self::connect_with_slot(ep, timeout_sec, readonly, 0)
    }

    /// Connect with deterministic round-robin starting offset across multi-CN `host1,host2,...` endpoints
    /// so parallel shard readers/writers balance across all Huawei DWS CN nodes while preserving full HA failover.
    pub fn connect_with_slot(
        ep: &EndpointConfig,
        timeout_sec: u64,
        readonly: bool,
        slot_idx: usize,
    ) -> Result<Self, String> {
        let raw_host = ep.host.trim();
        let dialect = normalize_pg_dialect(&ep.db_type);
        let default_port = if dialect == "DWS" { 8000 } else { 5432 };
        let base_port = if ep.port > 0 { ep.port } else { default_port };
        if raw_host.is_empty() || ep.dbname.trim().is_empty() || ep.user.trim().is_empty() {
            return Err(format!("{} 连接参数不完整 (host/dbname/user)", dialect));
        }

        let mut candidates = parse_host_port_candidates(raw_host, base_port);
        if candidates.is_empty() {
            return Err(format!("{} 主机地址格式无效: {}", dialect, raw_host));
        }
        if candidates.len() > 1 {
            let rot = slot_idx % candidates.len();
            candidates.rotate_left(rot);
        }

        let handshake_to = Duration::from_secs(timeout_sec.max(10));
        let sslmode_raw = ep.sslmode.trim().to_lowercase();
        let sslmode = if sslmode_raw.is_empty() {
            "prefer"
        } else {
            sslmode_raw.as_str()
        };

        let mut last_err = String::new();
        for (host, port) in &candidates {
            match Self::connect_single_endpoint(
                host,
                *port,
                &dialect,
                ep,
                handshake_to,
                sslmode,
                readonly,
            ) {
                Ok(conn) => return Ok(conn),
                Err(e) => {
                    last_err = e;
                }
            }
        }
        Err(last_err)
    }

    fn connect_single_endpoint(
        host: &str,
        port: u16,
        dialect: &str,
        ep: &EndpointConfig,
        handshake_to: Duration,
        sslmode: &str,
        readonly: bool,
    ) -> Result<Self, String> {
        let (first_tcp, sock_addr) = connect_tcp_any(host, port, handshake_to, dialect)?;
        let mut initial_tcp = Some(first_tcp);

        let verify_certs = sslmode == "verify-ca" || sslmode == "verify-full";
        let attempt_order: Vec<bool> = match sslmode {
            "disable" => vec![false],
            "require" | "verify-ca" | "verify-full" => vec![true],
            "allow" => vec![false, true],
            _ => vec![true, false], // "prefer" and any unrecognized mode default to prefer
        };

        let mut last_err = String::new();
        for (idx, try_tls) in attempt_order.iter().copied().enumerate() {
            let has_fallback = idx + 1 < attempt_order.len();
            let pre_tcp = initial_tcp.take();
            let neg_res = if try_tls {
                let allow_server_n = !matches!(sslmode, "require" | "verify-ca" | "verify-full");
                negotiate_tls_dual_stack(
                    pre_tcp,
                    sock_addr,
                    host,
                    handshake_to,
                    verify_certs,
                    allow_server_n,
                )
            } else if let Some(tcp) = pre_tcp {
                let raw_clone = tcp.try_clone().ok();
                Ok(NegotiatedTransport {
                    transport: PgTransport::Plain(tcp),
                    raw_clone,
                    peer_cert_der: None,
                    label: "plain".to_string(),
                })
            } else {
                open_plain_transport(sock_addr, handshake_to, dialect)
            };

            let negotiated = match neg_res {
                Ok(n) => n,
                Err(e) => {
                    last_err = e;
                    if has_fallback {
                        continue;
                    }
                    return Err(last_err);
                }
            };

            let mut conn = Self {
                io: PgIo::new(negotiated.transport),
                raw_tcp: negotiated.raw_clone,
                host: host.to_string(),
                port,
                dialect: dialect.to_string(),
                pid: 0,
                secret: 0,
                transport_used: negotiated.label.clone(),
                auth_used: String::new(),
                protocol_used: "3.0".to_string(),
                scratch: Vec::with_capacity(64 * 1024),
            };

            let auth_res = conn.startup_and_auth(
                &ep.user,
                &ep.password,
                &ep.dbname,
                PG_PROTOCOL_3_0,
                true,
                negotiated.peer_cert_der.as_deref(),
            );

            match auth_res {
                Ok(()) => {
                    conn.finalize_connected_session(readonly, false);
                    return Ok(conn);
                }
                Err(err) => {
                    drop(conn);
                    // Retry 1: StartupMessage parameter rejection -> retry with minimal libpq params (user + database)
                    if is_startup_param_rejection(&err) {
                        if let Ok(mut c2) = Self::connect_with_specific_startup(
                            sock_addr,
                            host,
                            port,
                            dialect,
                            ep,
                            handshake_to,
                            try_tls,
                            verify_certs,
                            PG_PROTOCOL_3_0,
                            false,
                        ) {
                            c2.finalize_connected_session(readonly, true);
                            return Ok(c2);
                        }
                    }
                    // Retry 2: Protocol 3.0 rejected on hardened openGauss/DWS -> retry openGauss Protocol 3.51
                    if is_protocol_version_rejection(&err) {
                        if let Ok(mut c2) = Self::connect_with_specific_startup(
                            sock_addr,
                            host,
                            port,
                            dialect,
                            ep,
                            handshake_to,
                            try_tls,
                            verify_certs,
                            OPENGAUSS_PROTOCOL_3_51,
                            true,
                        ) {
                            c2.finalize_connected_session(readonly, false);
                            return Ok(c2);
                        }
                    }
                    // Retry 3: libpq prefer/allow SSL <-> Plain switch on pg_hba SSL mismatch
                    if has_fallback && is_pg_hba_ssl_mismatch(&err) {
                        last_err = err;
                        continue;
                    }
                    return Err(err);
                }
            }
        }
        Err(if last_err.is_empty() {
            format!("连接 {} ({}:{}) 失败", dialect, host, port)
        } else {
            last_err
        })
    }

    #[allow(clippy::too_many_arguments)]
    fn connect_with_specific_startup(
        sock_addr: SocketAddr,
        host: &str,
        port: u16,
        dialect: &str,
        ep: &EndpointConfig,
        handshake_to: Duration,
        use_tls: bool,
        verify_certs: bool,
        proto_ver: u32,
        include_extra_startup_params: bool,
    ) -> Result<Self, String> {
        let negotiated = if use_tls {
            negotiate_tls_dual_stack(None, sock_addr, host, handshake_to, verify_certs, true)?
        } else {
            open_plain_transport(sock_addr, handshake_to, dialect)?
        };
        let mut conn = Self {
            io: PgIo::new(negotiated.transport),
            raw_tcp: negotiated.raw_clone,
            host: host.to_string(),
            port,
            dialect: dialect.to_string(),
            pid: 0,
            secret: 0,
            transport_used: negotiated.label,
            auth_used: String::new(),
            protocol_used: if proto_ver == OPENGAUSS_PROTOCOL_3_51 {
                "3.51".to_string()
            } else {
                "3.0".to_string()
            },
            scratch: Vec::with_capacity(64 * 1024),
        };
        conn.startup_and_auth(
            &ep.user,
            &ep.password,
            &ep.dbname,
            proto_ver,
            include_extra_startup_params,
            negotiated.peer_cert_der.as_deref(),
        )?;
        Ok(conn)
    }

    fn finalize_connected_session(&mut self, readonly: bool, set_client_encoding_post_auth: bool) {
        // After handshake succeeds, clear the short handshake SO_RCVTIMEO directly on the active
        // transport TcpStream (not only on the cloned raw_tcp handle!) so 100M+ row COPY TO STDOUT
        // queries with long DWS WLM/CU TTFB or MERGE commits never trip false os error 10060 read
        // timeouts on Windows. Dead links are caught by 15s/5s TCP Keepalive; user abort fires
        // sub-second out-of-band CancelRequest + socket shutdown.
        let active_tcp = self.io.transport.tcp_ref();
        let _ = active_tcp.set_read_timeout(None);
        let _ = active_tcp.set_write_timeout(Some(Duration::from_secs(3600)));
        if let Some(ref s) = self.raw_tcp {
            let _ = s.set_read_timeout(None);
            let _ = s.set_write_timeout(Some(Duration::from_secs(3600)));
        }
        if set_client_encoding_post_auth {
            let _ = self.exec_simple("SET client_encoding = 'UTF8'");
        }
        // Ensure NULL '\N' is always parsed literally even on DWS ORA/TD compatibility databases
        let _ = self.exec_simple("SET standard_conforming_strings = on");
        if readonly {
            let _ = self.exec_simple("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY");
        }
    }

    pub fn cancel_handle(&self) -> (CancelHandle, Option<TcpStream>) {
        (
            CancelHandle {
                host: self.host.clone(),
                port: self.port,
                pid: self.pid,
                secret: self.secret,
            },
            self.raw_tcp.as_ref().and_then(|s| s.try_clone().ok()),
        )
    }

    pub fn register_cancel(&self, coord: &CancelCoordinator) -> u64 {
        let (handle, sock_opt) = self.cancel_handle();
        coord.register_hook(Box::new(move || {
            handle.cancel_now();
            if let Some(s) = sock_opt.as_ref() {
                let _ = s.shutdown(Shutdown::Both);
            }
        }))
    }

    fn startup_and_auth(
        &mut self,
        user: &str,
        password: &str,
        dbname: &str,
        proto_ver: u32,
        include_extra_params: bool,
        peer_cert_der: Option<&[u8]>,
    ) -> Result<(), String> {
        let mut body = Vec::with_capacity(256);
        body.extend_from_slice(&proto_ver.to_be_bytes());
        let mut params: Vec<(&str, &str)> = vec![("user", user), ("database", dbname)];
        if include_extra_params {
            params.push(("client_encoding", "UTF8"));
            params.push(("application_name", "DataOG_Migrator_Rust"));
        }
        for (k, v) in params {
            body.extend_from_slice(k.as_bytes());
            body.push(0);
            body.extend_from_slice(v.as_bytes());
            body.push(0);
        }
        body.push(0);

        let total_len = (body.len() + 4) as u32;
        self.io
            .write_all_buffered(&total_len.to_be_bytes())
            .map_err(|e| format!("发送 Startup 失败: {}", e))?;
        self.io
            .write_all_buffered(&body)
            .map_err(|e| format!("发送 Startup 体失败: {}", e))?;
        self.io.flush().map_err(|e| format!("刷新 Startup 失败: {}", e))?;

        let mut scram_state: Option<ScramState> = None;

        loop {
            let mut msg = Vec::new();
            let tag = self
                .io
                .read_msg(&mut msg)
                .map_err(|e| format!("握手读取失败: {}", e))?;
            match tag {
                b'R' => {
                    if msg.len() < 4 {
                        return Err("认证响应格式异常".to_string());
                    }
                    let code = i32::from_be_bytes([msg[0], msg[1], msg[2], msg[3]]);
                    match code {
                        0 => {
                            if self.auth_used.is_empty() {
                                self.auth_used = "trust".to_string();
                            }
                        }
                        3 => {
                            self.auth_used = "cleartext".to_string();
                            let mut pwd = password.as_bytes().to_vec();
                            pwd.push(0);
                            self.io
                                .write_msg(b'p', &pwd)
                                .and_then(|_| self.io.flush())
                                .map_err(|e| format!("发送明文密码失败: {}", e))?;
                        }
                        5 => {
                            self.auth_used = "md5".to_string();
                            if msg.len() < 8 {
                                return Err("MD5 认证盐值缺失".to_string());
                            }
                            let salt = &msg[4..8];
                            let inner = md5_hex(&[password.as_bytes(), user.as_bytes()]);
                            let outer = md5_hex(&[inner.as_bytes(), salt]);
                            let mut resp = format!("md5{}", outer).into_bytes();
                            resp.push(0);
                            self.io
                                .write_msg(b'p', &resp)
                                .and_then(|_| self.io.flush())
                                .map_err(|e| format!("发送 MD5 认证失败: {}", e))?;
                        }
                        10 => {
                            let rest = &msg[4..];
                            let mechs = parse_sasl_mechanisms(rest);
                            let has_scram_plus = mechs.iter().any(|m| m == "SCRAM-SHA-256-PLUS");
                            let has_scram = mechs.iter().any(|m| m == "SCRAM-SHA-256");

                            if has_scram_plus || has_scram {
                                let (mech_name, st, init_msg) = if has_scram_plus {
                                    if let Some(der) = peer_cert_der {
                                        let cb_hash = compute_tls_server_end_point_hash(der);
                                        let (st, init_msg) = ScramState::start_plus(password, cb_hash);
                                        ("SCRAM-SHA-256-PLUS", st, init_msg)
                                    } else if has_scram {
                                        let (st, init_msg) = ScramState::start(password);
                                        ("SCRAM-SHA-256", st, init_msg)
                                    } else {
                                        return Err(
                                            "服务端仅允许 SCRAM-SHA-256-PLUS 通道绑定认证，但当前未捕获 TLS 服务端证书"
                                                .to_string(),
                                        );
                                    }
                                } else {
                                    let (st, init_msg) = ScramState::start(password);
                                    ("SCRAM-SHA-256", st, init_msg)
                                };

                                self.auth_used = mech_name.to_lowercase();
                                let mut payload = Vec::new();
                                payload.extend_from_slice(mech_name.as_bytes());
                                payload.push(0);
                                payload.extend_from_slice(&(init_msg.len() as i32).to_be_bytes());
                                payload.extend_from_slice(init_msg.as_bytes());
                                self.io
                                    .write_msg(b'p', &payload)
                                    .and_then(|_| self.io.flush())
                                    .map_err(|e| format!("发送 {} 首包失败: {}", mech_name, e))?;
                                scram_state = Some(st);
                            } else if rest.len() >= 4 {
                                // Huawei GaussDB(DWS) / openGauss AUTH_REQ_SHA256 (code=10)
                                let method = u32::from_be_bytes([rest[0], rest[1], rest[2], rest[3]]);
                                match method {
                                    0 => {
                                        // PLAIN_PASSWORD
                                        self.auth_used = "opengauss-plain".to_string();
                                        let mut pwd = password.as_bytes().to_vec();
                                        pwd.push(0);
                                        self.io
                                            .write_msg(b'p', &pwd)
                                            .and_then(|_| self.io.flush())
                                            .map_err(|e| format!("发送 GaussDB 明文认证失败: {}", e))?;
                                    }
                                    1 if rest.len() >= 8 => {
                                        // MD5_PASSWORD inside AUTH_REQ_SHA256
                                        self.auth_used = "opengauss-md5".to_string();
                                        let salt = &rest[4..8];
                                        let inner = md5_hex(&[password.as_bytes(), user.as_bytes()]);
                                        let outer = md5_hex(&[inner.as_bytes(), salt]);
                                        let mut resp = format!("md5{}", outer).into_bytes();
                                        resp.push(0);
                                        self.io
                                            .write_msg(b'p', &resp)
                                            .and_then(|_| self.io.flush())
                                            .map_err(|e| format!("发送 GaussDB MD5 认证失败: {}", e))?;
                                    }
                                    2 if rest.len() >= 76 => {
                                        // SHA256_PASSWORD (RFC5802): v3.50/v3.51/v3.0
                                        self.auth_used = "opengauss-sha256".to_string();
                                        let (random64, token8, server_sig, iters, explicit_iters) =
                                            parse_opengauss_challenge(&rest[4..])?;
                                        let proof_hex = compute_opengauss_sha256_proof(
                                            password,
                                            random64,
                                            token8,
                                            server_sig,
                                            iters,
                                            explicit_iters,
                                        )?;
                                        let mut payload = proof_hex.into_bytes();
                                        payload.push(0);
                                        self.io
                                            .write_msg(b'p', &payload)
                                            .and_then(|_| self.io.flush())
                                            .map_err(|e| format!("发送 GaussDB SHA-256 认证失败: {}", e))?;
                                    }
                                    3 if rest.len() >= 76 => {
                                        // SM3_PASSWORD inside AUTH_REQ_SHA256
                                        self.auth_used = "opengauss-sm3".to_string();
                                        let (random64, token8, server_sig, iters, explicit_iters) =
                                            parse_opengauss_challenge(&rest[4..])?;
                                        let proof_hex = compute_opengauss_sm3_proof(
                                            password,
                                            random64,
                                            token8,
                                            server_sig,
                                            iters,
                                            explicit_iters,
                                        )?;
                                        let mut payload = proof_hex.into_bytes();
                                        payload.push(0);
                                        self.io
                                            .write_msg(b'p', &payload)
                                            .and_then(|_| self.io.flush())
                                            .map_err(|e| format!("发送 GaussDB SM3 认证失败: {}", e))?;
                                    }
                                    _ => {
                                        return Err(format!(
                                            "不支持的 PG/DWS 认证机制 (code=10, method={}, len={})",
                                            method,
                                            rest.len()
                                        ));
                                    }
                                }
                            } else {
                                let as_txt = String::from_utf8_lossy(rest);
                                return Err(format!("不支持的 PG/DWS 认证机制 (code=10, mech={:?})", as_txt));
                            }
                        }
                        11 => {
                            if let Some(st) = scram_state.as_mut() {
                                let server_first = String::from_utf8_lossy(&msg[4..])
                                    .trim_end_matches('\0')
                                    .to_string();
                                let client_final = st.continue_step(&server_first)?;
                                self.io
                                    .write_msg(b'p', client_final.as_bytes())
                                    .and_then(|_| self.io.flush())
                                    .map_err(|e| format!("发送 SCRAM 终包失败: {}", e))?;
                            } else {
                                // Huawei GaussDB(DWS) / openGauss AUTH_REQ_MD5SHA256 (code=11):
                                // payload = random64code(64 hex bytes) + md5_salt(4 raw bytes)
                                self.auth_used = "opengauss-md5sha256".to_string();
                                let rest = &msg[4..];
                                if rest.len() < 68 {
                                    return Err(format!(
                                        "GaussDB AUTH_REQ_MD5SHA256 挑战包长度不足 (len={})",
                                        rest.len()
                                    ));
                                }
                                let resp = compute_opengauss_md5sha256_response(
                                    password,
                                    &rest[..64],
                                    &rest[64..68],
                                )?;
                                let mut payload = resp.into_bytes();
                                payload.push(0);
                                self.io
                                    .write_msg(b'p', &payload)
                                    .and_then(|_| self.io.flush())
                                    .map_err(|e| format!("发送 GaussDB MD5SHA256 认证失败: {}", e))?;
                            }
                        }
                        12 => {
                            // AuthenticationSASLFinal
                        }
                        13 => {
                            // Huawei GaussDB(DWS) / openGauss AUTH_REQ_SM3 (code=13)
                            self.auth_used = "opengauss-sm3".to_string();
                            let rest = &msg[4..];
                            let challenge_slice = if rest.len() >= 76
                                && matches!(
                                    u32::from_be_bytes([rest[0], rest[1], rest[2], rest[3]]),
                                    0..=3
                                )
                                && !is_ascii_hex(&rest[..4])
                            {
                                &rest[4..]
                            } else {
                                rest
                            };
                            let (random64, token8, server_sig, iters, explicit_iters) =
                                parse_opengauss_challenge(challenge_slice)?;
                            let proof_hex = compute_opengauss_sm3_proof(
                                password,
                                random64,
                                token8,
                                server_sig,
                                iters,
                                explicit_iters,
                            )?;
                            let mut payload = proof_hex.into_bytes();
                            payload.push(0);
                            self.io
                                .write_msg(b'p', &payload)
                                .and_then(|_| self.io.flush())
                                .map_err(|e| format!("发送 GaussDB SM3 认证失败: {}", e))?;
                        }
                        other => {
                            return Err(format!("不支持的 PG/DWS 认证类型 code={}", other));
                        }
                    }
                }
                b'K' => {
                    if msg.len() == 8 {
                        self.pid = i32::from_be_bytes([msg[0], msg[1], msg[2], msg[3]]);
                        self.secret = i32::from_be_bytes([msg[4], msg[5], msg[6], msg[7]]);
                    } else if msg.len() >= 12 {
                        let pid64 = i64::from_be_bytes([
                            msg[0], msg[1], msg[2], msg[3], msg[4], msg[5], msg[6], msg[7],
                        ]);
                        self.pid = pid64 as i32;
                        self.secret = i32::from_be_bytes([msg[8], msg[9], msg[10], msg[11]]);
                    }
                }
                b'S' | b'N' | b'A' | b'v' => {}
                b'E' => return Err(format_pg_error(&msg)),
                b'Z' => return Ok(()),
                _ => {}
            }
        }
    }

    /// Execute one or more simple SQL statements and wait for ReadyForQuery.
    pub fn exec_simple(&mut self, sql: &str) -> Result<Vec<Vec<Option<String>>>, String> {
        let mut q = sql.as_bytes().to_vec();
        q.push(0);
        self.io
            .write_msg(b'Q', &q)
            .and_then(|_| self.io.flush())
            .map_err(|e| format!("发送 SQL 失败: {}", e))?;

        let mut rows: Vec<Vec<Option<String>>> = Vec::new();
        let mut first_err: Option<String> = None;

        loop {
            let tag = self
                .io
                .read_msg(&mut self.scratch)
                .map_err(|e| format!("读取 SQL 响应失败: {}", e))?;
            match tag {
                b'D' => {
                    if let Some(r) = decode_data_row(&self.scratch) {
                        rows.push(r);
                    }
                }
                b'E' => {
                    if first_err.is_none() {
                        first_err = Some(format_pg_error(&self.scratch));
                    }
                }
                b'Z' => {
                    if let Some(err) = first_err {
                        return Err(err);
                    }
                    return Ok(rows);
                }
                b'T' | b'C' | b'I' | b'N' | b'S' | b'A' => {}
                _ => {}
            }
        }
    }

    /// Stream `COPY (<select_sql>) TO STDOUT` raw wire packets directly to `on_copy_data`.
    /// Automatically falls back from `WITH (FORMAT csv, NULL '\N')` -> `CSV NULL '\N'` -> streaming SELECT.
    pub fn stream_copy_out_csv<F>(
        &mut self,
        select_sql: &str,
        cancel: &CancelCoordinator,
        mut on_copy_data: F,
    ) -> Result<&'static str, String>
    where
        F: FnMut(&[u8]) -> Result<(), String>,
    {
        let clean_sql = select_sql.trim().trim_end_matches(';').trim();
        let copy_variants = [
            format!("COPY ({}) TO STDOUT WITH (FORMAT csv, NULL '\\N')", clean_sql),
            format!("COPY ({}) TO STDOUT CSV NULL '\\N'", clean_sql),
        ];

        for copy_sql in &copy_variants {
            if cancel.is_aborted() {
                return Err("任务已强行中止".to_string());
            }
            let mut q = copy_sql.as_bytes().to_vec();
            q.push(0);
            self.io
                .write_msg(b'Q', &q)
                .and_then(|_| self.io.flush())
                .map_err(|e| format!("发送 COPY TO STDOUT 失败: {}", e))?;

            let mut started_copy = false;
            let mut first_err: Option<String> = None;

            loop {
                let tag = self.io.read_msg(&mut self.scratch).map_err(|e| {
                    if e.kind() == io::ErrorKind::TimedOut || e.raw_os_error() == Some(10060) {
                        format!(
                            "COPY TO STDOUT 读取中断（大表长时间等待或网络/防火墙空闲断开，建议增大分片数拆分拉取）: {}",
                            e
                        )
                    } else {
                        format!("COPY TO STDOUT 读取中断: {}", e)
                    }
                })?;
                match tag {
                    b'H' => {
                        started_copy = true;
                    }
                    b'd' => {
                        if cancel.is_aborted() {
                            return Err("任务已强行中止".to_string());
                        }
                        if let Err(cb_err) = on_copy_data(&self.scratch) {
                            let (ch, sock) = self.cancel_handle();
                            ch.cancel_now();
                            if let Some(s) = sock {
                                let _ = s.shutdown(Shutdown::Both);
                            }
                            return Err(cb_err);
                        }
                    }
                    b'c' => {} // CopyDone
                    b'C' => {} // CommandComplete
                    b'E' => {
                        if first_err.is_none() {
                            first_err = Some(format_pg_error(&self.scratch));
                        }
                    }
                    b'Z' => {
                        if let Some(err) = first_err {
                            if !started_copy {
                                break;
                            }
                            return Err(err);
                        }
                        if started_copy {
                            return Ok("copy_out");
                        }
                        break;
                    }
                    b'N' | b'S' | b'A' => {}
                    _ => {}
                }
            }
        }

        // Graceful fallback: stream SimpleQuery SELECT DataRows and encode directly to PG CSV bytes.
        let mut q = select_sql.as_bytes().to_vec();
        q.push(0);
        self.io
            .write_msg(b'Q', &q)
            .and_then(|_| self.io.flush())
            .map_err(|e| format!("发送回退 SELECT 失败: {}", e))?;

        let mut row_buf = Vec::with_capacity(8192);
        let mut first_err: Option<String> = None;

        loop {
            let tag = self
                .io
                .read_msg(&mut self.scratch)
                .map_err(|e| format!("回退 SELECT 流读取失败: {}", e))?;
            match tag {
                b'D' => {
                    if cancel.is_aborted() {
                        return Err("任务已强行中止".to_string());
                    }
                    if let Some(row) = decode_data_row(&self.scratch) {
                        row_buf.clear();
                        write_pg_csv_row(&mut row_buf, &row);
                        if let Err(cb_err) = on_copy_data(&row_buf) {
                            let (ch, sock) = self.cancel_handle();
                            ch.cancel_now();
                            if let Some(s) = sock {
                                let _ = s.shutdown(Shutdown::Both);
                            }
                            return Err(cb_err);
                        }
                    }
                }
                b'E' => {
                    if first_err.is_none() {
                        first_err = Some(format_pg_error(&self.scratch));
                    }
                }
                b'Z' => {
                    if let Some(err) = first_err {
                        return Err(err);
                    }
                    return Ok("select_stream");
                }
                b'T' | b'C' | b'I' | b'N' | b'S' | b'A' => {}
                _ => {}
            }
        }
    }

    /// Stream `COPY (<select_sql>) TO STDOUT` with full custom CSV format options (HEADER, DELIMITER,
    /// NULL, QUOTE, ESCAPE, ENCODING), capturing exact `CommandComplete` `COPY <N>` row count and
    /// falling back seamlessly to `SELECT` DataRow streaming (preserving `RowDescription` headers and options).
    pub fn stream_copy_out_with_opts<F>(
        &mut self,
        select_sql: &str,
        opts: &CopyOutOptions,
        cancel: &CancelCoordinator,
        mut on_copy_data: F,
    ) -> Result<CopyOutResult, String>
    where
        F: FnMut(&[u8]) -> Result<(), String>,
    {
        let clean_sql = select_sql.trim().trim_end_matches(';').trim().to_string();
        let copy_variants = build_pg_copy_out_sqls(&clean_sql, opts);

        for copy_sql in &copy_variants {
            if cancel.is_aborted() {
                return Err("任务已强行中止".to_string());
            }
            let mut q = copy_sql.as_bytes().to_vec();
            q.push(0);
            self.io
                .write_msg(b'Q', &q)
                .and_then(|_| self.io.flush())
                .map_err(|e| format!("发送 COPY TO STDOUT 失败: {}", e))?;

            let mut started_copy = false;
            let mut command_rows: Option<u64> = None;
            let mut first_err: Option<String> = None;

            loop {
                let tag = self.io.read_msg(&mut self.scratch).map_err(|e| {
                    if e.kind() == io::ErrorKind::TimedOut || e.raw_os_error() == Some(10060) {
                        format!(
                            "COPY TO STDOUT 读取中断（大表长时间等待或网络/防火墙空闲断开，建议增大分片数拆分拉取）: {}",
                            e
                        )
                    } else {
                        format!("COPY TO STDOUT 读取中断: {}", e)
                    }
                })?;
                match tag {
                    b'H' => {
                        started_copy = true;
                    }
                    b'd' => {
                        if cancel.is_aborted() {
                            return Err("任务已强行中止".to_string());
                        }
                        if let Err(cb_err) = on_copy_data(&self.scratch) {
                            let (ch, sock) = self.cancel_handle();
                            ch.cancel_now();
                            if let Some(s) = sock {
                                let _ = s.shutdown(Shutdown::Both);
                            }
                            return Err(cb_err);
                        }
                    }
                    b'c' => {} // CopyDone
                    b'C' => {
                        if let Some(n) = parse_pg_command_rows(&self.scratch) {
                            command_rows = Some(n);
                        }
                    }
                    b'E' => {
                        if first_err.is_none() {
                            first_err = Some(format_pg_error(&self.scratch));
                        }
                    }
                    b'Z' => {
                        if let Some(err) = first_err {
                            if !started_copy {
                                break;
                            }
                            return Err(err);
                        }
                        if started_copy {
                            return Ok(CopyOutResult {
                                read_mode: "copy_out",
                                sql_used: copy_sql.clone(),
                                command_rows,
                                discovered_headers: Vec::new(),
                            });
                        }
                        break;
                    }
                    b'N' | b'S' | b'A' => {}
                    _ => {}
                }
            }
        }

        // Graceful fallback: stream SimpleQuery SELECT DataRows and format with exact CopyOutOptions.
        let mut q = clean_sql.as_bytes().to_vec();
        q.push(0);
        self.io
            .write_msg(b'Q', &q)
            .and_then(|_| self.io.flush())
            .map_err(|e| format!("发送回退 SELECT 失败: {}", e))?;

        let mut row_buf = Vec::with_capacity(8192);
        let mut first_err: Option<String> = None;
        let mut discovered_headers: Vec<String> = Vec::new();
        let mut data_rows = 0u64;

        loop {
            let tag = self
                .io
                .read_msg(&mut self.scratch)
                .map_err(|e| format!("回退 SELECT 流读取失败: {}", e))?;
            match tag {
                b'T' => {
                    discovered_headers = decode_row_description(&self.scratch);
                    if opts.header && !discovered_headers.is_empty() {
                        row_buf.clear();
                        let hdr_refs: Vec<Option<&str>> = discovered_headers
                            .iter()
                            .map(|h| Some(h.as_str()))
                            .collect();
                        write_pg_copy_out_fallback_row(&mut row_buf, &hdr_refs, opts);
                        if let Err(cb_err) = on_copy_data(&row_buf) {
                            let (ch, sock) = self.cancel_handle();
                            ch.cancel_now();
                            if let Some(s) = sock {
                                let _ = s.shutdown(Shutdown::Both);
                            }
                            return Err(cb_err);
                        }
                    }
                }
                b'D' => {
                    if cancel.is_aborted() {
                        return Err("任务已强行中止".to_string());
                    }
                    if let Some(row) = decode_data_row(&self.scratch) {
                        row_buf.clear();
                        let refs: Vec<Option<&str>> = row.iter().map(|c| c.as_deref()).collect();
                        write_pg_copy_out_fallback_row(&mut row_buf, &refs, opts);
                        data_rows += 1;
                        if let Err(cb_err) = on_copy_data(&row_buf) {
                            let (ch, sock) = self.cancel_handle();
                            ch.cancel_now();
                            if let Some(s) = sock {
                                let _ = s.shutdown(Shutdown::Both);
                            }
                            return Err(cb_err);
                        }
                    }
                }
                b'E' => {
                    if first_err.is_none() {
                        first_err = Some(format_pg_error(&self.scratch));
                    }
                }
                b'Z' => {
                    if let Some(err) = first_err {
                        return Err(err);
                    }
                    return Ok(CopyOutResult {
                        read_mode: "select_stream",
                        sql_used: clean_sql,
                        command_rows: Some(data_rows),
                        discovered_headers,
                    });
                }
                b'C' | b'I' | b'N' | b'S' | b'A' => {}
                _ => {}
            }
        }
    }

    /// Begin a persistent streaming `COPY fq (cols) FROM STDIN WITH (FORMAT csv, NULL '\N')` session
    /// with automatic fallback to legacy `CSV NULL '\N'` syntax.
    pub fn begin_copy_in(
        &mut self,
        schema_name: &str,
        table_name: &str,
        target_cols: &[String],
    ) -> Result<(), String> {
        self.begin_copy_in_with_opts(schema_name, table_name, target_cols, &CopyInOptions::default())
    }

    /// Begin a persistent streaming `COPY fq (cols) FROM STDIN` session with custom CSV delimiter/quote/NULL options.
    pub fn begin_copy_in_with_opts(
        &mut self,
        schema_name: &str,
        table_name: &str,
        target_cols: &[String],
        opts: &CopyInOptions,
    ) -> Result<(), String> {
        let variants = build_pg_copy_in_sqls(schema_name, table_name, target_cols, opts);

        let mut last_err = String::new();
        for (idx, copy_sql) in variants.iter().enumerate() {
            self.exec_simple("BEGIN")?;
            let mut q = copy_sql.as_bytes().to_vec();
            q.push(0);
            self.io
                .write_msg(b'Q', &q)
                .and_then(|_| self.io.flush())
                .map_err(|e| format!("启动 COPY FROM STDIN 失败: {}", e))?;

            loop {
                let tag = self
                    .io
                    .read_msg(&mut self.scratch)
                    .map_err(|e| format!("等待 CopyInResponse 失败: {}", e))?;
                match tag {
                    b'G' => return Ok(()),
                    b'E' => {
                        let err = format_pg_error(&self.scratch);
                        self.drain_to_ready();
                        let _ = self.exec_simple("ROLLBACK");
                        let low = err.to_lowercase();
                        if idx == 0
                            && (low.contains("42601")
                                || low.contains("syntax error")
                                || low.contains("语法错误"))
                        {
                            last_err = err;
                            break;
                        }
                        return Err(err);
                    }
                    b'N' | b'S' | b'A' => {}
                    b'Z' => {
                        let _ = self.exec_simple("ROLLBACK");
                        return Err("服务端未进入 COPY IN 状态".to_string());
                    }
                    _ => {}
                }
            }
        }
        Err(if last_err.is_empty() {
            "启动 COPY FROM STDIN 失败".to_string()
        } else {
            last_err
        })
    }

    #[allow(dead_code)]
    pub fn write_copy_in_bytes(&mut self, data: &[u8]) -> Result<(), String> {
        self.write_copy_in_bytes_with_progress(data, |_| {})
    }

    pub fn write_copy_in_bytes_with_progress<F>(&mut self, data: &[u8], mut on_frame: F) -> Result<(), String>
    where
        F: FnMut(usize),
    {
        let mut offset = 0usize;
        while offset < data.len() {
            let end = (offset + COPY_FRAME_SIZE).min(data.len());
            let frame_len = end - offset;
            self.io
                .write_msg(b'd', &data[offset..end])
                .and_then(|_| self.io.flush())
                .map_err(|e| format!("COPY IN 发送数据失败: {}", e))?;
            on_frame(frame_len);
            offset = end;
        }
        Ok(())
    }

    pub fn finish_copy_in_commit(&mut self) -> Result<u64, String> {
        self.io
            .write_msg(b'c', &[])
            .and_then(|_| self.io.flush())
            .map_err(|e| format!("发送 CopyDone 失败: {}", e))?;

        let mut rows_reported = 0u64;
        let mut first_err: Option<String> = None;
        loop {
            let tag = self
                .io
                .read_msg(&mut self.scratch)
                .map_err(|e| format!("读取 COPY 完成响应失败: {}", e))?;
            match tag {
                b'C' => {
                    let cmd_tag = String::from_utf8_lossy(&self.scratch);
                    let trimmed = cmd_tag.trim_end_matches('\0');
                    if let Some(last) = trimmed.split_whitespace().last() {
                        if let Ok(n) = last.parse::<u64>() {
                            rows_reported = n;
                        }
                    }
                }
                b'E' => {
                    if first_err.is_none() {
                        first_err = Some(format_pg_error(&self.scratch));
                    }
                }
                b'Z' => break,
                _ => {}
            }
        }
        if let Some(err) = first_err {
            let _ = self.exec_simple("ROLLBACK");
            return Err(err);
        }
        self.exec_simple("COMMIT")?;
        Ok(rows_reported)
    }

    pub fn abort_copy_in(&mut self, reason: &str) {
        let mut msg = reason.as_bytes().to_vec();
        msg.push(0);
        let _ = self.io.write_msg(b'f', &msg).and_then(|_| self.io.flush());
        self.drain_to_ready();
        let _ = self.exec_simple("ROLLBACK");
    }

    fn drain_to_ready(&mut self) {
        for _ in 0..64 {
            match self.io.read_msg(&mut self.scratch) {
                Ok(b'Z') | Err(_) => break,
                Ok(_) => {}
            }
        }
    }

    pub fn probe_replication_lag_ms(&mut self) -> Option<u64> {
        let rows = self
            .exec_simple(
                "SELECT COALESCE(MAX(EXTRACT(EPOCH FROM replay_lag) * 1000), 0)::bigint FROM pg_stat_replication",
            )
            .ok()?;
        let val = rows.first()?.first()?.as_ref()?;
        val.trim().parse::<f64>().ok().map(|v| v.max(0.0) as u64)
    }
}

impl Drop for PgConn {
    fn drop(&mut self) {
        let _ = self.io.write_msg(b'X', &[]).and_then(|_| self.io.flush());
    }
}

pub fn normalize_pg_dialect(raw: &str) -> String {
    let u = raw.trim().to_uppercase();
    if u.contains("DWS") || u.contains("GAUSS") {
        "DWS".to_string()
    } else if u.contains("KINGBASE") {
        "KINGBASE".to_string()
    } else {
        "PGSQL".to_string()
    }
}

pub fn quote_pg_ident(ident: &str) -> String {
    format!("\"{}\"", ident.trim().replace('"', "\"\""))
}

pub fn qualify_pg_table(schema_name: &str, table_name: &str) -> String {
    let s = schema_name.trim();
    if s.is_empty() {
        quote_pg_ident(table_name)
    } else {
        format!("{}.{}", quote_pg_ident(s), quote_pg_ident(table_name))
    }
}

#[allow(clippy::too_many_arguments)]
pub fn prepare_pg_target_table(
    conn: &mut PgConn,
    schema_name: &str,
    table_name: &str,
    create_ddl: &str,
    write_mode: &str,
    delete_where_sql: &str,
    auto_create: bool,
    is_resume: bool,
    truncate_method: &str,
    allow_empty_delete: bool,
) -> Result<Vec<String>, String> {
    let mut proofs = Vec::new();
    let fq = qualify_pg_table(schema_name, table_name);
    let mode = write_mode.trim().to_lowercase();

    if !is_resume && mode == "recreate" {
        let drop_sql = format!("DROP TABLE IF EXISTS {}", fq);
        conn.exec_simple(&drop_sql)?;
        proofs.push(drop_sql);
        if !create_ddl.trim().is_empty() {
            conn.exec_simple(create_ddl)?;
            proofs.push(create_ddl.to_string());
        }
    } else if auto_create && !create_ddl.trim().is_empty() {
        match conn.exec_simple(create_ddl) {
            Ok(_) => proofs.push(create_ddl.to_string()),
            Err(e) => {
                let low = e.to_lowercase();
                if !low.contains("already exists") && !low.contains("42p07") {
                    return Err(e);
                }
            }
        }
    }

    if !is_resume {
        if mode == "truncate" {
            let sql = if truncate_method.trim().eq_ignore_ascii_case("delete") {
                format!("DELETE FROM {}", fq)
            } else {
                format!("TRUNCATE TABLE {}", fq)
            };
            conn.exec_simple(&sql)?;
            proofs.push(sql);
        } else if mode == "delete_insert" {
            let clean_where = delete_where_sql.trim();
            if clean_where.is_empty() && !allow_empty_delete {
                return Err("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」".to_string());
            }
            let sql = if clean_where.is_empty() {
                format!("DELETE FROM {}", fq)
            } else {
                format!("DELETE FROM {} WHERE {}", fq, clean_where)
            };
            conn.exec_simple(&sql)?;
            proofs.push(sql);
        }
    }

    Ok(proofs)
}

fn build_pg_logical_merge_sqls(
    fq_tgt: &str,
    fq_stg: &str,
    target_cols: &[String],
    keys: &[String],
    non_keys: &[String],
    is_skip: bool,
) -> Vec<String> {
    let cols_csv = target_cols
        .iter()
        .map(|c| quote_pg_ident(c))
        .collect::<Vec<_>>()
        .join(", ");
    let keys_csv = keys
        .iter()
        .map(|k| quote_pg_ident(k))
        .collect::<Vec<_>>()
        .join(", ");
    let on_clause = keys
        .iter()
        .map(|k| format!("t.{} = s.{}", quote_pg_ident(k), quote_pg_ident(k)))
        .collect::<Vec<_>>()
        .join(" AND ");
    let dedup_src = format!("(SELECT DISTINCT ON ({}) {} FROM {}) AS s", keys_csv, cols_csv, fq_stg);

    let mut stmts = Vec::new();
    if !is_skip && !non_keys.is_empty() {
        let set_clause = non_keys
            .iter()
            .map(|c| format!("{} = s.{}", quote_pg_ident(c), quote_pg_ident(c)))
            .collect::<Vec<_>>()
            .join(", ");
        stmts.push(format!(
            "UPDATE {} AS t SET {} FROM {} WHERE {}",
            fq_tgt, set_clause, dedup_src, on_clause
        ));
    }
    stmts.push(format!(
        "INSERT INTO {} ({}) SELECT {} FROM {} WHERE NOT EXISTS (SELECT 1 FROM {} AS t WHERE {})",
        fq_tgt, cols_csv, cols_csv, dedup_src, fq_tgt, on_clause
    ));
    stmts
}

fn is_pg_missing_conflict_constraint_err(err: &str) -> bool {
    let low = err.to_lowercase();
    low.contains("42p10") || low.contains("no unique or exclusion constraint matching the on conflict")
}

#[allow(clippy::too_many_arguments)]
pub fn merge_pg_staging_to_target(
    conn: &mut PgConn,
    dialect: &str,
    schema_name: &str,
    staging_table: &str,
    target_table: &str,
    target_cols: &[String],
    key_cols: &[String],
    conflict_mode: &str,
    has_physical_unique_key: Option<bool>,
) -> Result<String, String> {
    let fq_stg = qualify_pg_table(schema_name, staging_table);
    let fq_tgt = qualify_pg_table(schema_name, target_table);
    let tgt_lookup: std::collections::HashMap<String, String> = target_cols
        .iter()
        .map(|c| (c.trim().to_lowercase(), c.clone()))
        .collect();
    let mut keys: Vec<String> = Vec::new();
    let mut key_lowers: std::collections::HashSet<String> = std::collections::HashSet::new();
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
    let is_skip = conflict_mode.trim().eq_ignore_ascii_case("skip");
    let non_keys: Vec<String> = target_cols
        .iter()
        .filter(|c| !key_lowers.contains(&c.trim().to_lowercase()))
        .cloned()
        .collect();
    let cols_csv = target_cols
        .iter()
        .map(|c| quote_pg_ident(c))
        .collect::<Vec<_>>()
        .join(", ");

    if dialect == "DWS" {
        let on_clause = keys
            .iter()
            .map(|k| format!("t.{} = s.{}", quote_pg_ident(k), quote_pg_ident(k)))
            .collect::<Vec<_>>()
            .join(" AND ");
        let src_vals = target_cols
            .iter()
            .map(|c| format!("s.{}", quote_pg_ident(c)))
            .collect::<Vec<_>>()
            .join(", ");
        let sql = if !is_skip && !non_keys.is_empty() {
            let set_clause = non_keys
                .iter()
                .map(|c| format!("t.{} = s.{}", quote_pg_ident(c), quote_pg_ident(c)))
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
        conn.exec_simple(&sql)?;
        return Ok(sql);
    }

    let exec_logical = |c: &mut PgConn| -> Result<String, String> {
        let stmts = build_pg_logical_merge_sqls(&fq_tgt, &fq_stg, target_cols, &keys, &non_keys, is_skip);
        c.exec_simple("BEGIN")?;
        for st in &stmts {
            if let Err(e) = c.exec_simple(st) {
                let _ = c.exec_simple("ROLLBACK");
                return Err(e);
            }
        }
        if let Err(e) = c.exec_simple("COMMIT") {
            let _ = c.exec_simple("ROLLBACK");
            return Err(e);
        }
        Ok(stmts.join(";\n"))
    };

    if has_physical_unique_key == Some(true) {
        let keys_csv = keys
            .iter()
            .map(|k| quote_pg_ident(k))
            .collect::<Vec<_>>()
            .join(", ");
        let native_sql = if !is_skip && !non_keys.is_empty() {
            let updates = non_keys
                .iter()
                .map(|c| format!("{} = EXCLUDED.{}", quote_pg_ident(c), quote_pg_ident(c)))
                .collect::<Vec<_>>()
                .join(", ");
            format!(
                "INSERT INTO {} ({}) SELECT {} FROM {} ON CONFLICT ({}) DO UPDATE SET {}",
                fq_tgt, cols_csv, cols_csv, fq_stg, keys_csv, updates
            )
        } else {
            format!(
                "INSERT INTO {} ({}) SELECT {} FROM {} ON CONFLICT ({}) DO NOTHING",
                fq_tgt, cols_csv, cols_csv, fq_stg, keys_csv
            )
        };
        match conn.exec_simple(&native_sql) {
            Ok(_) => return Ok(native_sql),
            Err(e) if is_pg_missing_conflict_constraint_err(&e) => {
                return exec_logical(conn);
            }
            Err(e) => return Err(e),
        }
    }

    exec_logical(conn)
}

fn open_plain_transport(
    sock_addr: SocketAddr,
    handshake_to: Duration,
    dialect: &str,
) -> Result<NegotiatedTransport, String> {
    let tcp = TcpStream::connect_timeout(&sock_addr, handshake_to)
        .map_err(|e| format!("连接 {} ({}) 失败: {}", dialect, sock_addr, e))?;
    configure_tcp_socket(&tcp, handshake_to);
    let raw_clone = tcp.try_clone().ok();
    Ok(NegotiatedTransport {
        transport: PgTransport::Plain(tcp),
        raw_clone,
        peer_cert_der: None,
        label: "plain".to_string(),
    })
}

fn send_ssl_request(tcp: &mut TcpStream) -> io::Result<u8> {
    let ssl_req: [u8; 8] = [0, 0, 0, 8, 0x04, 0xd2, 0x16, 0x2f];
    tcp.write_all(&ssl_req)?;
    tcp.flush()?;
    let mut reply = [0u8; 1];
    tcp.read_exact(&mut reply)?;
    Ok(reply[0])
}

fn upgrade_with_native_tls(
    tcp: TcpStream,
    host: &str,
    verify_certs: bool,
) -> Result<NegotiatedTransport, String> {
    let is_ip = host.parse::<IpAddr>().is_ok();
    let mut builder = NativeTlsConnector::builder();
    builder.min_protocol_version(Some(NativeTlsProtocol::Tlsv10));
    if !verify_certs {
        builder.danger_accept_invalid_certs(true);
        builder.danger_accept_invalid_hostnames(true);
    }
    if is_ip {
        // RFC 6066 prohibits literal IP addresses in TLS SNI host_name extension.
        builder.use_sni(false);
    }
    let connector = builder
        .build()
        .map_err(|e| format!("初始化系统 TLS 引擎失败: {}", e))?;
    let raw_clone = tcp.try_clone().ok();
    let domain = if is_ip { "" } else { host };
    let tls_stream = connector
        .connect(domain, tcp)
        .map_err(|e| format!("系统 TLS 握手失败: {}", e))?;
    let peer_cert_der = tls_stream
        .peer_certificate()
        .ok()
        .flatten()
        .and_then(|c| c.to_der().ok());
    Ok(NegotiatedTransport {
        transport: PgTransport::NativeTls(Box::new(tls_stream)),
        raw_clone,
        peer_cert_der,
        label: "tls(native-tls)".to_string(),
    })
}

fn upgrade_with_rustls(tcp: TcpStream, host: &str) -> Result<NegotiatedTransport, String> {
    let captured = Arc::new(Mutex::new(None));
    #[allow(deprecated)]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let cfg = ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|e| format!("初始化 rustls 协议失败: {}", e))?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(NoVerifyCert::new(captured.clone())))
        .with_no_client_auth();
    let server_name = ServerName::try_from(host.to_string())
        .unwrap_or_else(|_| ServerName::try_from("localhost".to_string()).unwrap());
    let client_conn = ClientConnection::new(Arc::new(cfg), server_name)
        .map_err(|e| format!("建立 rustls 会话失败: {}", e))?;
    let raw_clone = tcp.try_clone().ok();
    let mut tls_stream = StreamOwned::new(client_conn, tcp);
    while tls_stream.conn.is_handshaking() {
        tls_stream
            .conn
            .complete_io(&mut tls_stream.sock)
            .map_err(|e| format!("rustls 握手失败: {}", e))?;
    }
    let peer_cert_der = captured.lock().ok().and_then(|g| g.clone());
    Ok(NegotiatedTransport {
        transport: PgTransport::Rustls(Box::new(tls_stream)),
        raw_clone,
        peer_cert_der,
        label: "tls(rustls)".to_string(),
    })
}

/// Dual-stack TLS negotiation:
/// 1) Sends PostgreSQL SSLRequest; if server answers 'S', tries OS Native TLS (Schannel/SecureTransport/OpenSSL,
///    which supports all legacy/enterprise DWS TLS 1.0/1.1/1.2 CBC/DHE/RSA ciphers & SHA-1 certs);
/// 2) If Native TLS fails (e.g. older OS missing modern TLS 1.3/EC curve), opens a fresh socket and retries `rustls`;
/// 3) If server answers 'N' (or 'E'/EOF when `allow_server_n`), proceeds seamlessly in plain TCP.
fn negotiate_tls_dual_stack(
    existing_tcp: Option<TcpStream>,
    sock_addr: SocketAddr,
    host: &str,
    handshake_to: Duration,
    verify_certs: bool,
    allow_server_n: bool,
) -> Result<NegotiatedTransport, String> {
    let mut tcp = match existing_tcp {
        Some(t) => t,
        None => {
            let t = TcpStream::connect_timeout(&sock_addr, handshake_to)
                .map_err(|e| format!("连接 {} 失败: {}", sock_addr, e))?;
            configure_tcp_socket(&t, handshake_to);
            t
        }
    };

    match send_ssl_request(&mut tcp) {
        Ok(b'S') => {
            match upgrade_with_native_tls(tcp, host, verify_certs) {
                Ok(n) => Ok(n),
                Err(native_err) => {
                    // Fallback attempt 2: try rustls on a fresh socket if cert verification wasn't strictly required
                    if verify_certs {
                        return Err(native_err);
                    }
                    let mut tcp2 = match TcpStream::connect_timeout(&sock_addr, handshake_to) {
                        Ok(s) => s,
                        Err(_) => return Err(native_err),
                    };
                    configure_tcp_socket(&tcp2, handshake_to);
                    match send_ssl_request(&mut tcp2) {
                        Ok(b'S') => match upgrade_with_rustls(tcp2, host) {
                            Ok(r) => Ok(r),
                            Err(rustls_err) => Err(format!(
                                "TLS 双栈握手均失败 (native-tls: {}; rustls: {})",
                                native_err, rustls_err
                            )),
                        },
                        Ok(b'N') if allow_server_n => {
                            let raw_clone = tcp2.try_clone().ok();
                            Ok(NegotiatedTransport {
                                transport: PgTransport::Plain(tcp2),
                                raw_clone,
                                peer_cert_der: None,
                                label: "plain".to_string(),
                            })
                        }
                        _ => Err(native_err),
                    }
                }
            }
        }
        Ok(b'N') => {
            if !allow_server_n {
                Err("目标库未启用 SSL，但连接要求 sslmode=require".to_string())
            } else {
                let raw_clone = tcp.try_clone().ok();
                Ok(NegotiatedTransport {
                    transport: PgTransport::Plain(tcp),
                    raw_clone,
                    peer_cert_der: None,
                    label: "plain".to_string(),
                })
            }
        }
        Ok(b'E') if allow_server_n => {
            drop(tcp);
            open_plain_transport(sock_addr, handshake_to, "PG/DWS")
        }
        Ok(other) => Err(format!("SSLRequest 收到未知响应字节: 0x{:02x}", other)),
        Err(_) if allow_server_n => {
            drop(tcp);
            open_plain_transport(sock_addr, handshake_to, "PG/DWS")
        }
        Err(e) => Err(format!("读取 SSLRequest 响应失败: {}", e)),
    }
}

fn format_pg_error(payload: &[u8]) -> String {
    let mut msg = String::new();
    let mut detail = String::new();
    let mut code = String::new();
    let mut pos = 0usize;
    while pos < payload.len() {
        let kind = payload[pos];
        pos += 1;
        if kind == 0 {
            break;
        }
        let start = pos;
        while pos < payload.len() && payload[pos] != 0 {
            pos += 1;
        }
        let val = String::from_utf8_lossy(&payload[start..pos]).to_string();
        if pos < payload.len() {
            pos += 1;
        }
        match kind {
            b'M' => msg = val,
            b'D' => detail = val,
            b'C' => code = val,
            _ => {}
        }
    }
    if !detail.is_empty() {
        format!("[{}] {} ({})", code, msg, detail)
    } else if !code.is_empty() {
        format!("[{}] {}", code, msg)
    } else if !msg.is_empty() {
        msg
    } else {
        "PG/DWS 返回未知错误".to_string()
    }
}

fn parse_pg_command_rows(payload: &[u8]) -> Option<u64> {
    let s = String::from_utf8_lossy(payload);
    let trimmed = s.trim_end_matches('\0').trim();
    let mut parts = trimmed.split_whitespace();
    let cmd = parts.next()?;
    if cmd.eq_ignore_ascii_case("COPY") || cmd.eq_ignore_ascii_case("SELECT") {
        parts.last()?.parse::<u64>().ok()
    } else {
        None
    }
}

fn decode_row_description(payload: &[u8]) -> Vec<String> {
    if payload.len() < 2 {
        return Vec::new();
    }
    let ncols = u16::from_be_bytes([payload[0], payload[1]]) as usize;
    let mut pos = 2usize;
    let mut cols = Vec::with_capacity(ncols);
    for _ in 0..ncols {
        let name_start = pos;
        while pos < payload.len() && payload[pos] != 0 {
            pos += 1;
        }
        if pos >= payload.len() {
            break;
        }
        let name = String::from_utf8_lossy(&payload[name_start..pos]).to_string();
        cols.push(name);
        pos += 1; // skip NUL terminator
        if pos + 18 > payload.len() {
            break;
        }
        pos += 18; // table_oid(4) + attr_num(2) + type_oid(4) + type_len(2) + type_mod(4) + fmt(2)
    }
    cols
}

fn decode_data_row(payload: &[u8]) -> Option<Vec<Option<String>>> {
    if payload.len() < 2 {
        return None;
    }
    let ncols = u16::from_be_bytes([payload[0], payload[1]]) as usize;
    let mut pos = 2usize;
    let mut row = Vec::with_capacity(ncols);
    for _ in 0..ncols {
        if pos + 4 > payload.len() {
            return None;
        }
        let len = i32::from_be_bytes([payload[pos], payload[pos + 1], payload[pos + 2], payload[pos + 3]]);
        pos += 4;
        if len < 0 {
            row.push(None);
        } else {
            let ulen = len as usize;
            if pos + ulen > payload.len() {
                return None;
            }
            let s = String::from_utf8_lossy(&payload[pos..pos + ulen]).to_string();
            row.push(Some(s));
            pos += ulen;
        }
    }
    Some(row)
}

fn md5_hex(parts: &[&[u8]]) -> String {
    let mut h = Md5::new();
    for p in parts {
        h.update(p);
    }
    let d = h.finalize();
    bytes_to_hex(&d)
}

fn bytes_to_hex(bytes: &[u8]) -> String {
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut s, "{:02x}", b);
    }
    s
}

fn is_ascii_hex(bytes: &[u8]) -> bool {
    !bytes.is_empty() && bytes.iter().all(|b| b.is_ascii_hexdigit())
}

fn hex_to_bytes(hex: &[u8]) -> Result<Vec<u8>, String> {
    if (hex.len() & 1) != 0 {
        return Err("无效十六进制长度".to_string());
    }
    let mut out = Vec::with_capacity(hex.len() / 2);
    for i in (0..hex.len()).step_by(2) {
        let s = std::str::from_utf8(&hex[i..i + 2]).map_err(|_| "无效十六进制字符".to_string())?;
        let b = u8::from_str_radix(s, 16).map_err(|_| "无效十六进制字节".to_string())?;
        out.push(b);
    }
    Ok(out)
}

fn parse_sasl_mechanisms(rest: &[u8]) -> Vec<String> {
    // Reject binary openGauss AUTH_REQ_SHA256 payloads whose first byte is 0x00 (method u32 BE)
    if rest.is_empty() || rest[0] == 0 {
        return Vec::new();
    }
    rest.split(|&b| b == 0)
        .filter(|s| !s.is_empty())
        .filter_map(|s| std::str::from_utf8(s).ok())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_graphic()))
        .collect()
}

/// Compute RFC 5929 `tls-server-end-point` channel binding hash from X.509 leaf certificate DER.
/// Per RFC 5929 §4.1: MD5/SHA-1/SHA-256 certs use SHA-256; SHA-384 certs use SHA-384; SHA-512 certs use SHA-512.
fn compute_tls_server_end_point_hash(cert_der: &[u8]) -> Vec<u8> {
    // Signature algorithm OIDs:
    // sha384WithRSAEncryption: 1.2.840.113549.1.1.12 -> 06 09 2a 86 48 86 f7 0d 01 01 0c
    // ecdsa-with-SHA384:       1.2.840.10045.4.3.3   -> 06 08 2a 86 48 ce 3d 04 03 03
    // sha512WithRSAEncryption: 1.2.840.113549.1.1.13 -> 06 09 2a 86 48 86 f7 0d 01 01 0d
    // ecdsa-with-SHA512:       1.2.840.10045.4.3.4   -> 06 08 2a 86 48 ce 3d 04 03 04
    const OID_RSA_SHA384: &[u8] = &[0x06, 0x09, 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x0c];
    const OID_ECDSA_SHA384: &[u8] = &[0x06, 0x08, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x04, 0x03, 0x03];
    const OID_RSA_SHA512: &[u8] = &[0x06, 0x09, 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x0d];
    const OID_ECDSA_SHA512: &[u8] = &[0x06, 0x08, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x04, 0x03, 0x04];

    if contains_subslice(cert_der, OID_RSA_SHA512) || contains_subslice(cert_der, OID_ECDSA_SHA512) {
        Sha512::digest(cert_der).to_vec()
    } else if contains_subslice(cert_der, OID_RSA_SHA384) || contains_subslice(cert_der, OID_ECDSA_SHA384) {
        Sha384::digest(cert_der).to_vec()
    } else {
        Sha256::digest(cert_der).to_vec()
    }
}

fn contains_subslice(haystack: &[u8], needle: &[u8]) -> bool {
    !needle.is_empty() && haystack.windows(needle.len()).any(|w| w == needle)
}

type OpenGaussChallenge<'a> = (&'a [u8], &'a [u8], Option<&'a [u8]>, u32, bool);

/// Parse openGauss / Huawei GaussDB(DWS) challenge payload starting at `random64` (method u32 already stripped).
/// Handles protocol v3.50 (72B), v3.51 (76B), v3.0 without iter (136B), v3.0 with iter (140B),
/// plus variants carrying a trailing NUL terminator (+1 byte).
fn parse_opengauss_challenge(raw: &[u8]) -> Result<OpenGaussChallenge<'_>, String> {
    let data = if matches!(raw.len(), 73 | 77 | 137 | 141) && raw.last() == Some(&0) {
        &raw[..raw.len() - 1]
    } else {
        raw
    };
    if data.len() < 72 {
        return Err(format!("GaussDB 认证挑战包长度不足: {}", raw.len()));
    }
    let random64 = &data[0..64];
    let token8 = &data[64..72];
    let (server_sig, iters, explicit_iters) = match data.len() {
        72 => (None, 2048, false),
        76 => (
            None,
            u32::from_be_bytes([data[72], data[73], data[74], data[75]]),
            true,
        ),
        136 => (Some(&data[72..136]), 2048, false),
        n if n >= 140 => (
            Some(&data[72..136]),
            u32::from_be_bytes([data[136], data[137], data[138], data[139]]),
            true,
        ),
        other => {
            return Err(format!("未识别的 GaussDB 认证包长度: {}", other));
        }
    };
    if iters == 0 || iters > 5_000_000 {
        return Err(format!("GaussDB 认证迭代次数超出合理范围: {}", iters));
    }
    Ok((random64, token8, server_sig, iters, explicit_iters))
}

fn opengauss_sha256_matches_server_sig(salted_pwd: &[u8; 32], token: &[u8], server_sig_hex: &[u8]) -> bool {
    for label in [b"Sever Key".as_slice(), b"Server Key".as_slice()] {
        if let Ok(mut mac_sk) = HmacSha256::new_from_slice(salted_pwd) {
            mac_sk.update(label);
            let server_key = mac_sk.finalize().into_bytes();
            if let Ok(mut mac_sig) = HmacSha256::new_from_slice(&server_key) {
                mac_sig.update(token);
                let sig = mac_sig.finalize().into_bytes();
                let sig_hex = bytes_to_hex(&sig);
                if sig_hex.as_bytes().eq_ignore_ascii_case(server_sig_hex) {
                    return true;
                }
            }
        }
    }
    false
}

/// Compute openGauss / Huawei GaussDB(DWS) `RFC5802Algorithm` SHA-256 client proof (64 lowercase hex chars).
/// Auto-adapts KDF (SHA-1 vs SHA-256), iteration count (explicit / 2048 / 10000), and token byte form
/// locally against `server_signature` when provided (zero extra failed logins on server).
fn compute_opengauss_sha256_proof(
    password: &str,
    random64: &[u8],
    token8: &[u8],
    server_sig: Option<&[u8]>,
    iterations: u32,
    explicit_iterations: bool,
) -> Result<String, String> {
    let salt = hex_to_bytes(random64)?;
    let token_raw = hex_to_bytes(token8)?;

    let mut chosen_salted = [0u8; 32];
    pbkdf2_hmac::<Sha1>(password.as_bytes(), &salt, iterations, &mut chosen_salted);
    let mut chosen_token: Vec<u8> = token_raw.clone();

    if let Some(sig_hex) = server_sig {
        if sig_hex.len() == 64 && !opengauss_sha256_matches_server_sig(&chosen_salted, &chosen_token, sig_hex) {
            let iter_candidates: Vec<u32> = if explicit_iterations {
                vec![iterations]
            } else if iterations == 10_000 {
                vec![10_000, 2048]
            } else {
                vec![iterations, 10_000]
            };
            let token_candidates: [&[u8]; 2] = [&token_raw, token8];

            'search: for &it in &iter_candidates {
                let mut k_sha1 = [0u8; 32];
                pbkdf2_hmac::<Sha1>(password.as_bytes(), &salt, it, &mut k_sha1);
                let mut k_sha256 = [0u8; 32];
                pbkdf2_hmac::<Sha256>(password.as_bytes(), &salt, it, &mut k_sha256);

                for cand_k in [&k_sha1, &k_sha256] {
                    for &tok in &token_candidates {
                        if opengauss_sha256_matches_server_sig(cand_k, tok, sig_hex) {
                            chosen_salted = *cand_k;
                            chosen_token = tok.to_vec();
                            break 'search;
                        }
                    }
                }
            }
        }
    }

    let mut mac_ck = HmacSha256::new_from_slice(&chosen_salted).map_err(|_| "HMAC 初始化失败".to_string())?;
    mac_ck.update(b"Client Key");
    let client_key = mac_ck.finalize().into_bytes();

    let stored_key = Sha256::digest(client_key);
    let mut mac_sig = HmacSha256::new_from_slice(&stored_key).map_err(|_| "HMAC 初始化失败".to_string())?;
    mac_sig.update(&chosen_token);
    let hmac_res = mac_sig.finalize().into_bytes();

    let mut proof = [0u8; 32];
    for i in 0..32 {
        proof[i] = hmac_res[i] ^ client_key[i];
    }
    Ok(bytes_to_hex(&proof))
}

fn opengauss_sm3_matches_server_sig(salted_pwd: &[u8; 32], token: &[u8], server_sig_hex: &[u8]) -> bool {
    for label in [b"Sever Key".as_slice(), b"Server Key".as_slice()] {
        let server_key = hmac_sm3(salted_pwd, label);
        let sig = hmac_sm3(&server_key, token);
        let sig_hex = bytes_to_hex(&sig);
        if sig_hex.as_bytes().eq_ignore_ascii_case(server_sig_hex) {
            return true;
        }
    }
    false
}

/// Compute openGauss / Huawei GaussDB(DWS) SM3 `RFC5802Algorithm` client proof (64 lowercase hex chars).
fn compute_opengauss_sm3_proof(
    password: &str,
    random64: &[u8],
    token8: &[u8],
    server_sig: Option<&[u8]>,
    iterations: u32,
    explicit_iterations: bool,
) -> Result<String, String> {
    let salt = hex_to_bytes(random64)?;
    let token_raw = hex_to_bytes(token8)?;

    let mut chosen_salted = [0u8; 32];
    pbkdf2_hmac_sm3(password.as_bytes(), &salt, iterations, &mut chosen_salted);
    let mut chosen_token: Vec<u8> = token_raw.clone();

    if let Some(sig_hex) = server_sig {
        if sig_hex.len() == 64 && !opengauss_sm3_matches_server_sig(&chosen_salted, &chosen_token, sig_hex) {
            let iter_candidates: Vec<u32> = if explicit_iterations {
                vec![iterations]
            } else if iterations == 10_000 {
                vec![10_000, 2048]
            } else {
                vec![iterations, 10_000]
            };
            let token_candidates: [&[u8]; 2] = [&token_raw, token8];

            'search: for &it in &iter_candidates {
                let mut k_sm3 = [0u8; 32];
                pbkdf2_hmac_sm3(password.as_bytes(), &salt, it, &mut k_sm3);
                let mut k_sha1 = [0u8; 32];
                pbkdf2_hmac::<Sha1>(password.as_bytes(), &salt, it, &mut k_sha1);

                for cand_k in [&k_sm3, &k_sha1] {
                    for &tok in &token_candidates {
                        if opengauss_sm3_matches_server_sig(cand_k, tok, sig_hex) {
                            chosen_salted = *cand_k;
                            chosen_token = tok.to_vec();
                            break 'search;
                        }
                    }
                }
            }
        }
    }

    let client_key = hmac_sm3(&chosen_salted, b"Client Key");
    let stored_key = sm3_digest(&client_key);
    let hmac_res = hmac_sm3(&stored_key, &chosen_token);

    let mut proof = [0u8; 32];
    for i in 0..32 {
        proof[i] = hmac_res[i] ^ client_key[i];
    }
    Ok(bytes_to_hex(&proof))
}

/// Compute openGauss / Huawei GaussDB(DWS) `AUTH_REQ_MD5SHA256` (code=11) response.
fn compute_opengauss_md5sha256_response(
    password: &str,
    random64: &[u8],
    md5_salt: &[u8],
) -> Result<String, String> {
    let salt = hex_to_bytes(random64)?;
    let mut salted_pwd = [0u8; 32];
    pbkdf2_hmac::<Sha1>(password.as_bytes(), &salt, 2048, &mut salted_pwd);
    let mut mac_ck = HmacSha256::new_from_slice(&salted_pwd).map_err(|_| "HMAC 初始化失败".to_string())?;
    mac_ck.update(b"Client Key");
    let client_key = mac_ck.finalize().into_bytes();
    let stored_key = Sha256::digest(client_key);
    let stored_hex = bytes_to_hex(&stored_key);
    let digest = md5_hex(&[stored_hex.as_bytes(), md5_salt]);
    Ok(format!("md5{}", digest))
}

struct ScramState {
    password: String,
    client_nonce: String,
    client_first_bare: String,
    gs2_header: String,
    channel_binding_data: Option<Vec<u8>>,
}

impl ScramState {
    fn start(password: &str) -> (Self, String) {
        let mut raw = [0u8; 18];
        rand::thread_rng().fill_bytes(&mut raw);
        let nonce = B64.encode(raw);
        let bare = format!("n=,r={}", nonce);
        let gs2 = "n,,".to_string();
        let msg = format!("{}{}", gs2, bare);
        (
            Self {
                password: password.to_string(),
                client_nonce: nonce,
                client_first_bare: bare,
                gs2_header: gs2,
                channel_binding_data: None,
            },
            msg,
        )
    }

    fn start_plus(password: &str, tls_server_end_point_hash: Vec<u8>) -> (Self, String) {
        let mut raw = [0u8; 18];
        rand::thread_rng().fill_bytes(&mut raw);
        let nonce = B64.encode(raw);
        let bare = format!("n=,r={}", nonce);
        let gs2 = "p=tls-server-end-point,,".to_string();
        let msg = format!("{}{}", gs2, bare);
        (
            Self {
                password: password.to_string(),
                client_nonce: nonce,
                client_first_bare: bare,
                gs2_header: gs2,
                channel_binding_data: Some(tls_server_end_point_hash),
            },
            msg,
        )
    }

    fn continue_step(&mut self, server_first: &str) -> Result<String, String> {
        let clean_first = server_first.trim_end_matches('\0');
        let mut full_nonce = "";
        let mut salt_b64 = "";
        let mut iters: u32 = 4096;
        for part in clean_first.split(',') {
            if let Some(v) = part.strip_prefix("r=") {
                full_nonce = v;
            } else if let Some(v) = part.strip_prefix("s=") {
                salt_b64 = v;
            } else if let Some(v) = part.strip_prefix("i=") {
                iters = v.trim().parse::<u32>().unwrap_or(4096);
            }
        }
        if !full_nonce.starts_with(&self.client_nonce) || salt_b64.is_empty() {
            return Err("SCRAM 服务端响应参数无效".to_string());
        }
        let salt = B64
            .decode(salt_b64)
            .map_err(|e| format!("SCRAM salt 解码失败: {}", e))?;

        let mut salted_pwd = [0u8; 32];
        pbkdf2_hmac::<Sha256>(self.password.as_bytes(), &salt, iters, &mut salted_pwd);

        let mut mac_ck = HmacSha256::new_from_slice(&salted_pwd).map_err(|_| "SCRAM HMAC 失败".to_string())?;
        mac_ck.update(b"Client Key");
        let client_key = mac_ck.finalize().into_bytes();

        let stored_key = Sha256::digest(client_key);
        let mut cb_input = self.gs2_header.as_bytes().to_vec();
        if let Some(ref cb) = self.channel_binding_data {
            cb_input.extend_from_slice(cb);
        }
        let client_final_no_proof = format!("c={},r={}", B64.encode(&cb_input), full_nonce);
        let auth_msg = format!(
            "{},{},{}",
            self.client_first_bare, clean_first, client_final_no_proof
        );

        let mut mac_sig = HmacSha256::new_from_slice(&stored_key).map_err(|_| "SCRAM HMAC 失败".to_string())?;
        mac_sig.update(auth_msg.as_bytes());
        let client_sig = mac_sig.finalize().into_bytes();

        let mut proof = [0u8; 32];
        for i in 0..32 {
            proof[i] = client_key[i] ^ client_sig[i];
        }
        Ok(format!("{},p={}", client_final_no_proof, B64.encode(proof)))
    }
}

#[allow(dead_code)]
fn _keep_buffered_types_used(_r: Option<BufReader<TcpStream>>, _w: Option<BufWriter<TcpStream>>) {}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::sync::mpsc;
    use std::thread;

    fn make_ep(db_type: &str, host: &str, port: u16, user: &str, password: &str, sslmode: &str) -> EndpointConfig {
        EndpointConfig {
            db_type: db_type.to_string(),
            host: host.to_string(),
            port,
            dbname: "gaussdb".to_string(),
            default_schema: "public".to_string(),
            user: user.to_string(),
            password: password.to_string(),
            sslmode: sslmode.to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: std::collections::HashMap::new(),
        }
    }

    fn write_backend_msg(s: &mut TcpStream, tag: u8, payload: &[u8]) {
        let len = (payload.len() + 4) as u32;
        let mut hdr = [0u8; 5];
        hdr[0] = tag;
        hdr[1..5].copy_from_slice(&len.to_be_bytes());
        s.write_all(&hdr).unwrap();
        if !payload.is_empty() {
            s.write_all(payload).unwrap();
        }
        s.flush().unwrap();
    }

    fn read_frontend_msg(s: &mut TcpStream) -> (u8, Vec<u8>) {
        let mut hdr = [0u8; 5];
        s.read_exact(&mut hdr).unwrap();
        let len = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
        let mut body = vec![0u8; len - 4];
        if !body.is_empty() {
            s.read_exact(&mut body).unwrap();
        }
        (hdr[0], body)
    }

    fn read_startup_skipping_ssl(s: &mut TcpStream) -> Vec<u8> {
        let mut len_b = [0u8; 4];
        s.read_exact(&mut len_b).unwrap();
        let mut len = u32::from_be_bytes(len_b) as usize;
        let mut body = vec![0u8; len - 4];
        s.read_exact(&mut body).unwrap();
        if len == 8 && body == [0x04, 0xd2, 0x16, 0x2f] {
            s.write_all(b"N").unwrap();
            s.flush().unwrap();
            s.read_exact(&mut len_b).unwrap();
            len = u32::from_be_bytes(len_b) as usize;
            body = vec![0u8; len - 4];
            s.read_exact(&mut body).unwrap();
        }
        body
    }

    fn handle_startup_md5(s: &mut TcpStream, expected_user: &str, expected_pwd: &str) {
        let _ = read_startup_skipping_ssl(s);
        let salt = [0x11u8, 0x22, 0x33, 0x44];
        let mut auth = Vec::new();
        auth.extend_from_slice(&5i32.to_be_bytes());
        auth.extend_from_slice(&salt);
        write_backend_msg(s, b'R', &auth);

        let (tag, pwd_msg) = read_frontend_msg(s);
        assert_eq!(tag, b'p');
        let got = String::from_utf8_lossy(&pwd_msg).trim_end_matches('\0').to_string();
        let inner = md5_hex(&[expected_pwd.as_bytes(), expected_user.as_bytes()]);
        let expected = format!("md5{}", md5_hex(&[inner.as_bytes(), &salt]));
        assert_eq!(got, expected);

        write_backend_msg(s, b'R', &0i32.to_be_bytes());
        let mut bk = Vec::new();
        bk.extend_from_slice(&4242i32.to_be_bytes());
        bk.extend_from_slice(&9999i32.to_be_bytes());
        write_backend_msg(s, b'K', &bk);
        write_backend_msg(s, b'Z', b"I");
    }

    #[test]
    fn test_pg_wire_md5_copy_out_copy_in_and_cancel_request() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let (cancel_tx, cancel_rx) = mpsc::channel::<(i32, i32)>();

        let srv = thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            handle_startup_md5(&mut s, "dws_user", "s3cr3t!");

            let mut received_copy_in = Vec::new();
            loop {
                let (tag, payload) = read_frontend_msg(&mut s);
                if tag == b'X' {
                    break;
                }
                assert_eq!(tag, b'Q');
                let sql = String::from_utf8_lossy(&payload).trim_end_matches('\0').to_string();
                if sql.starts_with("SET ") || sql == "BEGIN" || sql == "COMMIT" {
                    write_backend_msg(&mut s, b'C', b"OK\0");
                    write_backend_msg(&mut s, b'Z', b"I");
                } else if sql.starts_with("COPY (SELECT") {
                    write_backend_msg(&mut s, b'H', &[0, 0, 2, 0, 0, 0, 0]);
                    write_backend_msg(&mut s, b'd', b"1,\"hello\nworld\"\n");
                    write_backend_msg(&mut s, b'd', b"2,\\N\n");
                    write_backend_msg(&mut s, b'c', &[]);
                    write_backend_msg(&mut s, b'C', b"COPY 2\0");
                    write_backend_msg(&mut s, b'Z', b"I");
                } else if sql.starts_with("COPY ") && sql.contains("FROM STDIN") {
                    write_backend_msg(&mut s, b'G', &[0, 0, 2, 0, 0, 0, 0]);
                    loop {
                        let (ctag, cdata) = read_frontend_msg(&mut s);
                        if ctag == b'd' {
                            received_copy_in.extend_from_slice(&cdata);
                        } else if ctag == b'c' {
                            break;
                        }
                    }
                    write_backend_msg(&mut s, b'C', b"COPY 2\0");
                    write_backend_msg(&mut s, b'Z', b"T");
                }
            }

            let (mut s2, _) = listener.accept().unwrap();
            let mut pkt = [0u8; 16];
            s2.read_exact(&mut pkt).unwrap();
            let code = u32::from_be_bytes([pkt[4], pkt[5], pkt[6], pkt[7]]);
            assert_eq!(code, 80877102);
            let pid = i32::from_be_bytes([pkt[8], pkt[9], pkt[10], pkt[11]]);
            let secret = i32::from_be_bytes([pkt[12], pkt[13], pkt[14], pkt[15]]);
            let _ = cancel_tx.send((pid, secret));
            received_copy_in
        });

        let ep = make_ep("DWS", "127.0.0.1", port, "dws_user", "s3cr3t!", "prefer");
        let mut conn = PgConn::connect(&ep, 5, true).unwrap();
        assert_eq!(conn.pid, 4242);
        assert_eq!(conn.secret, 9999);
        assert_eq!(conn.auth_used, "md5");
        assert_eq!(conn.transport_used, "plain");

        let cancel = CancelCoordinator::new();
        let mut captured = Vec::new();
        let mode = conn
            .stream_copy_out_csv("SELECT id, note FROM public.demo", &cancel, |chunk| {
                captured.extend_from_slice(chunk);
                Ok(())
            })
            .unwrap();
        assert_eq!(mode, "copy_out");
        assert_eq!(captured, b"1,\"hello\nworld\"\n2,\\N\n");

        conn.begin_copy_in("public", "demo_tgt", &["id".to_string(), "note".to_string()])
            .unwrap();
        conn.write_copy_in_bytes(&captured).unwrap();
        let rows = conn.finish_copy_in_commit().unwrap();
        assert_eq!(rows, 2);

        let (chandle, _) = conn.cancel_handle();
        drop(conn);
        chandle.cancel_now();

        let (cpid, csec) = cancel_rx.recv_timeout(Duration::from_secs(3)).unwrap();
        assert_eq!((cpid, csec), (4242, 9999));
        let server_got = srv.join().unwrap();
        assert_eq!(server_got, captured);
    }

    #[test]
    fn test_opengauss_sha256_sm3_md5sha256_and_trailing_nul() {
        let r64 = b"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        let t8 = b"deadbeef";
        let sha1_svsig = b"7d212d78fa97a5bdd76bd05d4e134518d109f23b376a99023b3157b2f28289f9";
        let expected_sha1_proof = "8fa3da25c940bb2363d45da93d99d3d2ba05988f7a0e796178f3ef965b7d3a23";
        let sha256_svsig = b"6d0bcfde50a5abc6080ebf6db50eecf154d4c9c623f16b1f9d9e041f8b227f8c";
        let expected_sha256_proof = "ebf9bbbdc8d4b9dc31fdde959cdd83282891615bbe1a5b59a8cff46fe8b26bf7";

        // v3.51 with trailing NUL byte (77 bytes after method)
        let mut pkt_351_nul = Vec::new();
        pkt_351_nul.extend_from_slice(r64);
        pkt_351_nul.extend_from_slice(t8);
        pkt_351_nul.extend_from_slice(&2048u32.to_be_bytes());
        pkt_351_nul.push(0);
        let (pr, pt, psig, pi, pe) = parse_opengauss_challenge(&pkt_351_nul).unwrap();
        assert_eq!(pr, r64);
        assert_eq!(pt, t8);
        assert!(psig.is_none());
        assert_eq!(pi, 2048);
        assert!(pe);
        let p_351 = compute_opengauss_sha256_proof("Gauss@2026!", pr, pt, psig, pi, pe).unwrap();
        assert_eq!(p_351, expected_sha1_proof);

        // v3.0 with server_signature + iteration + trailing NUL (141 bytes after method)
        let mut pkt_30 = Vec::new();
        pkt_30.extend_from_slice(r64);
        pkt_30.extend_from_slice(t8);
        pkt_30.extend_from_slice(sha1_svsig);
        pkt_30.extend_from_slice(&2048u32.to_be_bytes());
        pkt_30.push(0);
        let (pr2, pt2, psig2, pi2, pe2) = parse_opengauss_challenge(&pkt_30).unwrap();
        assert_eq!(psig2, Some(sha1_svsig.as_slice()));
        let p_30 = compute_opengauss_sha256_proof("Gauss@2026!", pr2, pt2, psig2, pi2, pe2).unwrap();
        assert_eq!(p_30, expected_sha1_proof);

        // Auto-adapt to SHA-256 PBKDF2
        let p_alt = compute_opengauss_sha256_proof("Gauss@2026!", pr2, pt2, Some(sha256_svsig.as_slice()), pi2, pe2).unwrap();
        assert_eq!(p_alt, expected_sha256_proof);

        // SM3 end-to-end TCP mock (AUTH_REQ_SM3 code=13)
        let expected_sm3 = compute_opengauss_sm3_proof("Gauss@2026!", r64, t8, None, 2048, true).unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let srv = thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            let _ = read_startup_skipping_ssl(&mut s);
            let mut auth = Vec::new();
            auth.extend_from_slice(&13i32.to_be_bytes());
            auth.extend_from_slice(r64);
            auth.extend_from_slice(t8);
            auth.extend_from_slice(&2048u32.to_be_bytes());
            write_backend_msg(&mut s, b'R', &auth);

            let (ptag, pbody) = read_frontend_msg(&mut s);
            assert_eq!(ptag, b'p');
            let got = String::from_utf8_lossy(&pbody).trim_end_matches('\0').to_string();
            assert_eq!(got, expected_sm3);
            write_backend_msg(&mut s, b'R', &0i32.to_be_bytes());
            write_backend_msg(&mut s, b'Z', b"I");
            loop {
                let (qtag, _) = read_frontend_msg(&mut s);
                if qtag == b'X' {
                    break;
                }
                write_backend_msg(&mut s, b'C', b"OK\0");
                write_backend_msg(&mut s, b'Z', b"I");
            }
        });

        let ep = make_ep("DWS", "127.0.0.1", port, "dws_user", "Gauss@2026!", "prefer");
        let conn = PgConn::connect(&ep, 5, true).unwrap();
        assert_eq!(conn.auth_used, "opengauss-sm3");
        drop(conn);
        srv.join().unwrap();

        // AUTH_REQ_MD5SHA256 (code=11 without prior SCRAM) end-to-end mock
        let salt4 = [0xaa, 0xbb, 0xcc, 0xdd];
        let expected_md5sha = compute_opengauss_md5sha256_response("Gauss@2026!", r64, &salt4).unwrap();
        let listener2 = TcpListener::bind("127.0.0.1:0").unwrap();
        let port2 = listener2.local_addr().unwrap().port();
        let srv2 = thread::spawn(move || {
            let (mut s, _) = listener2.accept().unwrap();
            let _ = read_startup_skipping_ssl(&mut s);
            let mut auth = Vec::new();
            auth.extend_from_slice(&11i32.to_be_bytes());
            auth.extend_from_slice(r64);
            auth.extend_from_slice(&salt4);
            write_backend_msg(&mut s, b'R', &auth);
            let (ptag, pbody) = read_frontend_msg(&mut s);
            assert_eq!(ptag, b'p');
            let got = String::from_utf8_lossy(&pbody).trim_end_matches('\0').to_string();
            assert_eq!(got, expected_md5sha);
            write_backend_msg(&mut s, b'R', &0i32.to_be_bytes());
            write_backend_msg(&mut s, b'Z', b"I");
            loop {
                let (qtag, _) = read_frontend_msg(&mut s);
                if qtag == b'X' {
                    break;
                }
                write_backend_msg(&mut s, b'C', b"OK\0");
                write_backend_msg(&mut s, b'Z', b"I");
            }
        });
        let ep2 = make_ep("DWS", "127.0.0.1", port2, "dws_user", "Gauss@2026!", "disable");
        let conn2 = PgConn::connect(&ep2, 5, true).unwrap();
        assert_eq!(conn2.auth_used, "opengauss-md5sha256");
        drop(conn2);
        srv2.join().unwrap();
    }

    #[test]
    fn test_pg_wire_scram_sha256_and_legacy_copy_in_fallback() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let expected_pwd = "Scram#Pass99";

        let srv = thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            let _ = read_startup_skipping_ssl(&mut s);

            let mut sasl = Vec::new();
            sasl.extend_from_slice(&10i32.to_be_bytes());
            sasl.extend_from_slice(b"SCRAM-SHA-256-PLUS\0SCRAM-SHA-256\0\0");
            write_backend_msg(&mut s, b'R', &sasl);

            let (tag, init_body) = read_frontend_msg(&mut s);
            assert_eq!(tag, b'p');
            let nul_pos = init_body.iter().position(|&b| b == 0).unwrap();
            assert_eq!(&init_body[..nul_pos], b"SCRAM-SHA-256");
            let c_init = String::from_utf8(init_body[nul_pos + 5..].to_vec()).unwrap();
            let c_bare = c_init.strip_prefix("n,,").unwrap();
            let c_nonce = c_bare.strip_prefix("n=,r=").unwrap();

            let full_nonce = format!("{}SERVERNONCE42", c_nonce);
            let salt_raw = b"0123456789abcdef";
            let salt_b64 = B64.encode(salt_raw);
            let server_first = format!("r={},s={},i=4096\0", full_nonce, salt_b64);
            let mut cont = Vec::new();
            cont.extend_from_slice(&11i32.to_be_bytes());
            cont.extend_from_slice(server_first.as_bytes());
            write_backend_msg(&mut s, b'R', &cont);

            let (tag2, final_body) = read_frontend_msg(&mut s);
            assert_eq!(tag2, b'p');
            let c_final = String::from_utf8(final_body).unwrap();
            let (no_proof, got_proof_b64) = c_final.rsplit_once(",p=").unwrap();

            let mut salted = [0u8; 32];
            pbkdf2_hmac::<Sha256>(expected_pwd.as_bytes(), salt_raw, 4096, &mut salted);
            let mut mac_ck = HmacSha256::new_from_slice(&salted).unwrap();
            mac_ck.update(b"Client Key");
            let ck = mac_ck.finalize().into_bytes();
            let sk = Sha256::digest(ck);
            let clean_first = server_first.trim_end_matches('\0');
            let auth_msg = format!("{},{},{}", c_bare, clean_first, no_proof);
            let mut mac_sig = HmacSha256::new_from_slice(&sk).unwrap();
            mac_sig.update(auth_msg.as_bytes());
            let csig = mac_sig.finalize().into_bytes();
            let mut exp_proof = [0u8; 32];
            for i in 0..32 {
                exp_proof[i] = ck[i] ^ csig[i];
            }
            assert_eq!(got_proof_b64, B64.encode(exp_proof));

            let mut fin = Vec::new();
            fin.extend_from_slice(&12i32.to_be_bytes());
            fin.extend_from_slice(b"v=ok");
            write_backend_msg(&mut s, b'R', &fin);
            write_backend_msg(&mut s, b'R', &0i32.to_be_bytes());
            write_backend_msg(&mut s, b'Z', b"I");

            let mut legacy_seen = false;
            loop {
                let (qtag, payload) = read_frontend_msg(&mut s);
                if qtag == b'X' {
                    break;
                }
                let sql = String::from_utf8_lossy(&payload).trim_end_matches('\0').to_string();
                if sql.contains("WITH (FORMAT csv") {
                    write_backend_msg(&mut s, b'E', b"C42601\0Msyntax error at WITH\0\0");
                    write_backend_msg(&mut s, b'Z', b"E");
                } else if sql.contains("CSV NULL") {
                    legacy_seen = true;
                    write_backend_msg(&mut s, b'G', &[0, 0, 1, 0, 0]);
                    loop {
                        let (ct, _) = read_frontend_msg(&mut s);
                        if ct == b'c' {
                            break;
                        }
                    }
                    write_backend_msg(&mut s, b'C', b"COPY 1\0");
                    write_backend_msg(&mut s, b'Z', b"T");
                } else {
                    write_backend_msg(&mut s, b'C', b"OK\0");
                    write_backend_msg(&mut s, b'Z', b"I");
                }
            }
            legacy_seen
        });

        let ep = make_ep("PGSQL", "127.0.0.1", port, "pg_user", expected_pwd, "prefer");
        let mut conn = PgConn::connect(&ep, 5, false).unwrap();
        assert_eq!(conn.auth_used, "scram-sha-256");
        conn.begin_copy_in("public", "demo", &["id".to_string()]).unwrap();
        conn.write_copy_in_bytes(b"1\n").unwrap();
        assert_eq!(conn.finish_copy_in_commit().unwrap(), 1);
        drop(conn);
        assert!(srv.join().unwrap());
    }

    #[test]
    fn test_pg_wire_dual_stack_tls_prefer_fallback_and_multihost_failover() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();

        let srv = thread::spawn(move || {
            // Connection 1: native-tls attempt -> accept 'S', send bogus TLS bytes
            let (mut s1, _) = listener.accept().unwrap();
            let mut req = [0u8; 8];
            s1.read_exact(&mut req).unwrap();
            assert_eq!(req, [0, 0, 0, 8, 0x04, 0xd2, 0x16, 0x2f]);
            s1.write_all(b"S").unwrap();
            s1.flush().unwrap();
            let _ = s1.write_all(b"NOT_VALID_TLS_1");
            drop(s1);

            // Connection 2: rustls fallback attempt -> accept 'S', send bogus TLS bytes
            let (mut s2, _) = listener.accept().unwrap();
            s2.read_exact(&mut req).unwrap();
            assert_eq!(req, [0, 0, 0, 8, 0x04, 0xd2, 0x16, 0x2f]);
            s2.write_all(b"S").unwrap();
            s2.flush().unwrap();
            let _ = s2.write_all(b"NOT_VALID_TLS_2");
            drop(s2);

            // Connection 3: sslmode=prefer falls back to plain TCP Startup directly!
            let (mut s3, _) = listener.accept().unwrap();
            let mut len_b = [0u8; 4];
            s3.read_exact(&mut len_b).unwrap();
            let len = u32::from_be_bytes(len_b) as usize;
            let mut body = vec![0u8; len - 4];
            s3.read_exact(&mut body).unwrap();
            assert_eq!(&body[0..4], &PG_PROTOCOL_3_0.to_be_bytes());
            write_backend_msg(&mut s3, b'R', &0i32.to_be_bytes());
            write_backend_msg(&mut s3, b'Z', b"I");
            loop {
                let (qtag, _) = read_frontend_msg(&mut s3);
                if qtag == b'X' {
                    break;
                }
                write_backend_msg(&mut s3, b'C', b"OK\0");
                write_backend_msg(&mut s3, b'Z', b"I");
            }
        });

        // Also test multi-host HA parsing: dead port 1 first, live port second
        let multi = format!("127.0.0.1:1,127.0.0.1:{}", port);
        let ep = make_ep("DWS", &multi, port, "dws_user", "p", "prefer");
        let conn = PgConn::connect(&ep, 5, true).unwrap();
        assert_eq!(conn.transport_used, "plain");
        drop(conn);
        srv.join().unwrap();
    }

    #[test]
    fn test_scram_plus_channel_binding_and_host_parser() {
        let cert = b"dummy-x509-leaf-der-bytes";
        let cb_hash = compute_tls_server_end_point_hash(cert);
        assert_eq!(cb_hash.len(), 32);
        let (mut st, init) = ScramState::start_plus("p@ss", cb_hash.clone());
        assert!(init.starts_with("p=tls-server-end-point,,n=,r="));
        let nonce = st.client_nonce.clone();
        let sf = format!("r={}srv,s={},i=4096", nonce, B64.encode(b"0123456789abcdef"));
        let fin = st.continue_step(&sf).unwrap();
        let mut expected_cb_in = b"p=tls-server-end-point,,".to_vec();
        expected_cb_in.extend_from_slice(&cb_hash);
        assert!(fin.starts_with(&format!("c={},", B64.encode(&expected_cb_in))));

        let cands = parse_host_port_candidates("10.0.0.1:8000, 10.0.0.2, [::1]:5432", 8000);
        assert_eq!(
            cands,
            vec![
                ("10.0.0.1".to_string(), 8000),
                ("10.0.0.2".to_string(), 8000),
                ("::1".to_string(), 5432),
            ]
        );
    }

    #[test]
    fn test_pg_wire_clears_read_timeout_after_auth_and_round_robins_multi_cn() {
        let l1 = TcpListener::bind("127.0.0.1:0").unwrap();
        let l2 = TcpListener::bind("127.0.0.1:0").unwrap();
        let p1 = l1.local_addr().unwrap().port();
        let p2 = l2.local_addr().unwrap().port();

        let spawn_one = |listener: TcpListener| {
            thread::spawn(move || {
                let (mut s, _) = listener.accept().unwrap();
                let _ = read_startup_skipping_ssl(&mut s);
                write_backend_msg(&mut s, b'R', &0i32.to_be_bytes());
                write_backend_msg(&mut s, b'Z', b"I");
                loop {
                    let (qtag, _) = read_frontend_msg(&mut s);
                    if qtag == b'X' {
                        break;
                    }
                    write_backend_msg(&mut s, b'C', b"OK\0");
                    write_backend_msg(&mut s, b'Z', b"I");
                }
            })
        };
        let t1 = spawn_one(l1);
        let t2 = spawn_one(l2);

        let multi = format!("127.0.0.1:{},127.0.0.1:{}", p1, p2);
        let ep = make_ep("DWS", &multi, p1, "u", "p", "disable");
        let c0 = PgConn::connect_with_slot(&ep, 10, true, 0).unwrap();
        let c1 = PgConn::connect_with_slot(&ep, 10, true, 1).unwrap();
        assert_eq!(c0.port, p1);
        assert_eq!(c1.port, p2);
        assert_eq!(c0.io.transport.tcp_ref().read_timeout().unwrap(), None);
        assert_eq!(c1.io.transport.tcp_ref().read_timeout().unwrap(), None);
        drop(c0);
        drop(c1);
        t1.join().unwrap();
        t2.join().unwrap();
    }

    #[test]
    fn test_pg_logical_merge_sqls_and_42p10_detection() {
        let cols = vec!["biz_id".to_string(), "amt".to_string(), "note".to_string()];
        let keys = vec!["biz_id".to_string()];
        let non_keys = vec!["amt".to_string(), "note".to_string()];

        let upd_stmts = build_pg_logical_merge_sqls(
            "\"dw\".\"tgt\"",
            "\"dw\".\"stg\"",
            &cols,
            &keys,
            &non_keys,
            false,
        );
        assert_eq!(upd_stmts.len(), 2);
        assert!(upd_stmts[0].contains("UPDATE \"dw\".\"tgt\" AS t SET \"amt\" = s.\"amt\", \"note\" = s.\"note\" FROM (SELECT DISTINCT ON (\"biz_id\")"));
        assert!(upd_stmts[1].contains("INSERT INTO \"dw\".\"tgt\""));
        assert!(upd_stmts[1].contains("WHERE NOT EXISTS"));

        let skip_stmts = build_pg_logical_merge_sqls(
            "\"dw\".\"tgt\"",
            "\"dw\".\"stg\"",
            &cols,
            &keys,
            &non_keys,
            true,
        );
        assert_eq!(skip_stmts.len(), 1);
        assert!(!skip_stmts[0].contains("UPDATE "));
        assert!(skip_stmts[0].contains("WHERE NOT EXISTS"));

        assert!(is_pg_missing_conflict_constraint_err(
            "ERROR: [42P10] there is no unique or exclusion constraint matching the ON CONFLICT specification"
        ));
    }
}
