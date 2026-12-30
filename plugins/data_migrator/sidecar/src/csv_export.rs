//! Ultra-fast streaming CSV Export engine (`job_mode = "csv_export"`) for:
//! - Huawei GaussDB(DWS) / PostgreSQL / openGauss / KingbaseES:
//!   - Path A (`dws_zero_parse_copy_out`): Zero-parse direct `COPY (...) TO STDOUT` raw wire stream
//!     straight into a 4 MB buffered writer or streaming Gzip/Zstd encoder + streaming SHA-256 + SIMD
//!     `memchr` quote-aware row counter (with PostgreSQL `CommandComplete` `COPY <N>` verification).
//!   - Path B (`dws_transcode_copy_out`): Multi-core borrowed row parsing (`for_each_pg_csv_row_borrowed`),
//!     zero-alloc unmasked cell passthrough + inline PII masking, custom CSV formatting (delimiter/quote/
//!     escape/NULL/CRLF), `encoding_rs` GB18030 / UTF-16LE transcoding, and exact-boundary row splitting.
//! - Transwarp Inceptor / ArgoDB (`inceptor_columnar_csv_export`):
//!   - High-speed HS2-V6+ Zero-AST columnar `FetchResults` (up to 50,000 rows/page, `TColumn.nulls`
//!     bitmask, `TBinaryColumn`) with warm session pooling, multi-shard parallel reading, and optional
//!     `GetResultSetMetadata` header auto-discovery for custom read-only `SELECT` SQL.
//! - MySQL / OceanBase / TiDB / Doris / StarRocks & SQLite (`mysql_streaming_csv_export` / `sqlite_streaming_csv_export`):
//!   - Streaming cursor extraction feeding the same multi-core formatter/masker/transcoder/splitter/compressor.

use crate::diag::{DiagTracer, ShardMetrics};
use crate::inceptor_wire::{InceptorConn, InceptorConnPool};
use crate::masking::{for_each_pg_csv_row_borrowed, CsvChunkSplitter, RowMasker};
use crate::mysql_wire::{open_mysql_conn, register_mysql_cancel, stream_mysql_to_csv_with_headers};
use crate::pg_wire::{CopyOutOptions, PgConn};
use crate::pipeline::{classify_dialect, resolve_shard_select_sqls, DialectFamily, StageError};
use crate::protocol::{
    CancelCoordinator, CsvExportFileSpec, CsvExportSpec, Emitter, EndpointConfig, JobEnvelope,
    ShardSpec,
};
use crate::sqlite_engine::{open_sqlite_readonly, register_sqlite_cancel, stream_sqlite_to_csv_with_headers};
use crate::telemetry::Telemetry;
use crossbeam_channel::bounded;
use encoding_rs::GB18030;
use flate2::write::GzEncoder;
use flate2::Compression;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{self, BufWriter, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Instant;

const EXPORT_IO_BUF_BYTES: usize = 4 * 1024 * 1024; // 4 MB buffered writer for high-throughput SSD/NVMe writes

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExportEncoding {
    Utf8,
    Utf8Bom,
    Gb18030,
    Utf16Le,
    Utf16Be,
}

impl ExportEncoding {
    pub fn parse(raw: &str) -> Self {
        let low = raw.trim().to_lowercase().replace('_', "-");
        match low.as_str() {
            "" | "utf-8-bom" | "utf8-bom" | "utf-8-sig" | "utf8-sig" => ExportEncoding::Utf8Bom,
            "utf-8" | "utf8" | "ascii" => ExportEncoding::Utf8,
            "gb18030" | "gbk" | "gb2312" | "cp936" => ExportEncoding::Gb18030,
            "utf-16le" | "utf-16-le" | "utf16le" | "utf-16" | "utf16" => ExportEncoding::Utf16Le,
            "utf-16be" | "utf-16-be" | "utf16be" => ExportEncoding::Utf16Be,
            _ => ExportEncoding::Utf8Bom,
        }
    }

    pub fn canonical_label(self) -> &'static str {
        match self {
            ExportEncoding::Utf8 => "utf-8",
            ExportEncoding::Utf8Bom => "utf-8-bom",
            ExportEncoding::Gb18030 => "gb18030",
            ExportEncoding::Utf16Le => "utf-16le",
            ExportEncoding::Utf16Be => "utf-16be",
        }
    }

    pub fn bom_bytes(self) -> &'static [u8] {
        match self {
            ExportEncoding::Utf8Bom => &[0xEF, 0xBB, 0xBF],
            ExportEncoding::Utf16Le => &[0xFF, 0xFE],
            ExportEncoding::Utf16Be => &[0xFE, 0xFF],
            ExportEncoding::Utf8 | ExportEncoding::Gb18030 => &[],
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExportCompression {
    None,
    Gzip,
    Zstd,
}

impl ExportCompression {
    pub fn parse(raw: &str, output_path: &str) -> Self {
        let low = raw.trim().to_lowercase();
        match low.as_str() {
            "gzip" | "gz" => ExportCompression::Gzip,
            "zstd" | "zst" => ExportCompression::Zstd,
            "none" => ExportCompression::None,
            "auto" => {
                let lp = output_path.to_lowercase();
                if lp.ends_with(".gz") || lp.ends_with(".gzip") {
                    ExportCompression::Gzip
                } else if lp.ends_with(".zst") || lp.ends_with(".zstd") {
                    ExportCompression::Zstd
                } else {
                    ExportCompression::None
                }
            }
            _ => ExportCompression::None,
        }
    }

    pub fn canonical_label(self) -> &'static str {
        match self {
            ExportCompression::None => "none",
            ExportCompression::Gzip => "gzip",
            ExportCompression::Zstd => "zstd",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OverwritePolicy {
    Overwrite,
    Rename,
}

impl OverwritePolicy {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_lowercase().as_str() {
            "rename" | "auto_rename" | "keep_both" => OverwritePolicy::Rename,
            _ => OverwritePolicy::Overwrite,
        }
    }
}

#[derive(Debug, Clone)]
pub struct ExportFormat {
    pub encoding: ExportEncoding,
    pub delimiter: u8,
    pub quote: u8,
    pub escape: u8,
    pub null_token: String,
    pub line_ending: &'static [u8],
    pub compression: ExportCompression,
    pub include_header: bool,
    pub split_rows: u64,
    pub row_limit: u64,
    pub overwrite_policy: OverwritePolicy,
}

fn parse_ascii_delim(s: &str, default: u8) -> u8 {
    match s {
        "\\t" | "\t" => b'\t',
        "\\x01" | "\x01" => b'\x01',
        _ => {
            let b = s.as_bytes();
            if b.len() == 1 && b[0] > 0 && b[0] < 128 {
                b[0]
            } else {
                default
            }
        }
    }
}

fn parse_optional_ascii_byte(s: &str) -> u8 {
    if s.is_empty() {
        return 0;
    }
    let b = s.as_bytes();
    if b.len() == 1 && b[0] < 128 {
        b[0]
    } else {
        0
    }
}

impl ExportFormat {
    pub fn from_spec(spec: &CsvExportSpec) -> Self {
        let encoding = ExportEncoding::parse(&spec.encoding);
        let delimiter = parse_ascii_delim(&spec.delimiter, b',');
        let quote = if spec.quote_char.is_empty() {
            b'"'
        } else {
            parse_optional_ascii_byte(&spec.quote_char)
        };
        let esc_raw = parse_optional_ascii_byte(&spec.escape_char);
        let escape = if esc_raw != 0 { esc_raw } else { quote };
        let line_ending: &'static [u8] = match spec.line_ending.trim().to_lowercase().as_str() {
            "crlf" | "\r\n" | "windows" => b"\r\n",
            _ => b"\n",
        };
        let compression = ExportCompression::parse(&spec.compression, &spec.output_path);
        let overwrite_policy = OverwritePolicy::parse(&spec.overwrite_policy);

        Self {
            encoding,
            delimiter,
            quote,
            escape,
            null_token: spec.null_token.clone(),
            line_ending,
            compression,
            include_header: spec.include_header,
            split_rows: spec.split_rows,
            row_limit: spec.row_limit,
            overwrite_policy,
        }
    }

    /// Evaluate whether a DWS / PGSQL / openGauss / Kingbase export qualifies for Zero-Parse Direct `COPY TO STDOUT`.
    pub fn resolve_zero_parse_copy_out_opts(
        &self,
        allow_zero_parse: bool,
        has_masker: bool,
        use_pg_header: bool,
    ) -> Option<CopyOutOptions> {
        if !allow_zero_parse || has_masker {
            return None;
        }
        if !matches!(self.encoding, ExportEncoding::Utf8 | ExportEncoding::Utf8Bom) {
            return None;
        }
        if self.line_ending != b"\n" {
            return None;
        }
        if self.split_rows > 0 {
            return None;
        }
        if self.delimiter == 0 || matches!(self.delimiter, b'\r' | b'\n' | b'\'' | b'\\') {
            return None;
        }
        if self.quote == 0
            || self.quote == self.delimiter
            || matches!(self.quote, b'\r' | b'\n' | b'\'' | b'\\')
        {
            return None;
        }
        if self.escape != 0
            && (self.escape == self.delimiter
                || matches!(self.escape, b'\r' | b'\n' | b'\''))
        {
            return None;
        }
        if self.null_token.len() > 32
            || self.null_token.contains('\'')
            || self.null_token.contains('\r')
            || self.null_token.contains('\n')
        {
            return None;
        }
        Some(CopyOutOptions {
            header: use_pg_header,
            delimiter: self.delimiter,
            quote: self.quote,
            escape: if self.escape != 0 { self.escape } else { self.quote },
            null_str: self.null_token.clone(),
            encoding: "UTF8".to_string(),
        })
    }
}

/// Split an output path into `(parent_dir, stem, compound_ext)` preserving compound extensions like `.csv.gz` / `.csv.zst`.
pub fn split_stem_and_compound_ext(output_path: &Path) -> (PathBuf, String, String) {
    let parent = output_path
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."));
    let fname = output_path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("export.csv");
    let low = fname.to_lowercase();
    for compound in [".csv.gz", ".csv.zst", ".tsv.gz", ".tsv.zst", ".txt.gz", ".txt.zst"] {
        if low.ends_with(compound) && fname.len() > compound.len() {
            let cut = fname.len() - compound.len();
            return (parent, fname[..cut].to_string(), fname[cut..].to_string());
        }
    }
    if let Some(dot) = fname.rfind('.') {
        if dot > 0 && dot + 1 < fname.len() {
            return (parent, fname[..dot].to_string(), fname[dot..].to_string());
        }
    }
    (parent, fname.to_string(), String::new())
}

/// Resolve base `(parent_dir, effective_stem, ext)` honoring `overwrite_policy = "rename"`.
pub fn resolve_output_base(
    output_path: &Path,
    split_rows: u64,
    policy: OverwritePolicy,
) -> (PathBuf, String, String) {
    let (parent, stem, ext) = split_stem_and_compound_ext(output_path);
    if policy == OverwritePolicy::Overwrite {
        return (parent, stem, ext);
    }
    let probe_path = |cand_stem: &str| -> PathBuf {
        if split_rows > 0 {
            parent.join(format!("{}_part0001{}", cand_stem, ext))
        } else {
            parent.join(format!("{}{}", cand_stem, ext))
        }
    };
    if !probe_path(&stem).exists() {
        return (parent, stem, ext);
    }
    for n in 1u64..100_000 {
        let cand = format!("{}_{}", stem, n);
        if !probe_path(&cand).exists() {
            return (parent, cand, ext);
        }
    }
    (parent, format!("{}_{}", stem, std::process::id()), ext)
}

pub fn format_part_path(
    parent: &Path,
    base_stem: &str,
    ext: &str,
    split_rows: u64,
    part_idx: usize,
) -> PathBuf {
    if split_rows > 0 {
        parent.join(format!("{}_part{:04}{}", base_stem, part_idx, ext))
    } else {
        parent.join(format!("{}{}", base_stem, ext))
    }
}

/// Cross-platform atomic file replace (`rename` on Unix, `MoveFileExW(REPLACE_EXISTING)` on Windows).
fn atomic_replace_file(tmp: &Path, dst: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        fs::rename(tmp, dst)
    }
    #[cfg(windows)]
    {
        use std::os::windows::ffi::OsStrExt;
        const MOVEFILE_REPLACE_EXISTING: u32 = 0x1;
        const MOVEFILE_WRITE_THROUGH: u32 = 0x8;
        #[link(name = "kernel32")]
        extern "system" {
            fn MoveFileExW(
                lp_existing_file_name: *const u16,
                lp_new_file_name: *const u16,
                dw_flags: u32,
            ) -> i32;
        }
        let src_w: Vec<u16> = tmp
            .as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let dst_w: Vec<u16> = dst
            .as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let ok = unsafe {
            MoveFileExW(
                src_w.as_ptr(),
                dst_w.as_ptr(),
                MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
            )
        };
        if ok != 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        if dst.exists() {
            let _ = fs::remove_file(dst);
        }
        fs::rename(tmp, dst)
    }
}

/// Streaming SHA-256 + exact on-disk byte counter writer.
struct HashingDiskWriter<W: Write> {
    inner: W,
    hasher: Sha256,
    bytes_written: u64,
}

impl<W: Write> HashingDiskWriter<W> {
    fn new(inner: W) -> Self {
        Self {
            inner,
            hasher: Sha256::new(),
            bytes_written: 0,
        }
    }

    #[inline]
    fn bytes_written(&self) -> u64 {
        self.bytes_written
    }

    fn finish(mut self) -> io::Result<(W, String, u64)> {
        self.inner.flush()?;
        let digest = self.hasher.finalize();
        let mut hex = String::with_capacity(64);
        for b in digest {
            use std::fmt::Write as _;
            let _ = write!(&mut hex, "{:02x}", b);
        }
        Ok((self.inner, hex, self.bytes_written))
    }
}

impl<W: Write> Write for HashingDiskWriter<W> {
    #[inline]
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let n = self.inner.write(buf)?;
        self.hasher.update(&buf[..n]);
        self.bytes_written += n as u64;
        Ok(n)
    }

    #[inline]
    fn flush(&mut self) -> io::Result<()> {
        self.inner.flush()
    }
}

enum ExportEncoder {
    None(HashingDiskWriter<BufWriter<File>>),
    Gzip(GzEncoder<HashingDiskWriter<BufWriter<File>>>),
    Zstd(zstd::stream::write::Encoder<'static, HashingDiskWriter<BufWriter<File>>>),
}

impl ExportEncoder {
    #[inline]
    fn write_all(&mut self, data: &[u8]) -> io::Result<()> {
        match self {
            ExportEncoder::None(w) => w.write_all(data),
            ExportEncoder::Gzip(w) => w.write_all(data),
            ExportEncoder::Zstd(w) => w.write_all(data),
        }
    }

    #[inline]
    fn disk_bytes_so_far(&self) -> u64 {
        match self {
            ExportEncoder::None(w) => w.bytes_written(),
            ExportEncoder::Gzip(w) => w.get_ref().bytes_written(),
            ExportEncoder::Zstd(w) => w.get_ref().bytes_written(),
        }
    }

    fn finish_and_sync(self) -> io::Result<(String, u64)> {
        let hw = match self {
            ExportEncoder::None(w) => w,
            ExportEncoder::Gzip(w) => w.finish()?,
            ExportEncoder::Zstd(w) => w.finish()?,
        };
        let (mut bw, hex, size) = hw.finish()?;
        bw.flush()?;
        let file = bw.into_inner().map_err(|e| e.into_error())?;
        file.sync_all()?;
        drop(file); // Explicitly close file handle BEFORE atomic rename (critical on Windows)
        Ok((hex, size))
    }
}

/// RAII atomic CSV file writer writing to `<target>.tmp.<pid>` -> `sync_all()` -> atomic replace.
/// Unconditionally deletes `.tmp.<pid>` on Drop if uncommitted (cancel / error).
pub struct AtomicCsvFileWriter {
    part_idx: usize,
    final_path: PathBuf,
    tmp_path: PathBuf,
    compression: ExportCompression,
    encoding: ExportEncoding,
    encoder: Option<ExportEncoder>,
    rows_written: u64,
}

impl AtomicCsvFileWriter {
    pub fn create(
        final_path: PathBuf,
        part_idx: usize,
        compression: ExportCompression,
        encoding: ExportEncoding,
    ) -> Result<Self, String> {
        if let Some(parent) = final_path.parent() {
            if !parent.as_os_str().is_empty() {
                fs::create_dir_all(parent)
                    .map_err(|e| format!("创建 CSV 导出目录失败 ({}): {}", parent.display(), e))?;
            }
        }
        let pid = std::process::id();
        let tmp_name = format!(
            "{}.tmp.{}",
            final_path
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("export.csv"),
            pid
        );
        let tmp_path = final_path
            .parent()
            .unwrap_or_else(|| Path::new("."))
            .join(tmp_name);

        let file = File::create(&tmp_path)
            .map_err(|e| format!("创建临时导出文件失败 ({}): {}", tmp_path.display(), e))?;
        let bw = BufWriter::with_capacity(EXPORT_IO_BUF_BYTES, file);
        let hw = HashingDiskWriter::new(bw);

        let encoder = match compression {
            ExportCompression::None => ExportEncoder::None(hw),
            // Level 3 gzip is ~3-4x faster than default level 6 on CSV data with nearly identical compression ratio.
            ExportCompression::Gzip => ExportEncoder::Gzip(GzEncoder::new(hw, Compression::new(3))),
            ExportCompression::Zstd => {
                let mut z = zstd::stream::write::Encoder::new(hw, 3)
                    .map_err(|e| format!("初始化 Zstd 压缩流失败: {}", e))?;
                let threads = thread::available_parallelism()
                    .map(|n| n.get().min(8) as u32)
                    .unwrap_or(2);
                if threads > 1 {
                    let _ = z.multithread(threads);
                }
                ExportEncoder::Zstd(z)
            }
        };

        Ok(Self {
            part_idx,
            final_path,
            tmp_path,
            compression,
            encoding,
            encoder: Some(encoder),
            rows_written: 0,
        })
    }

    #[inline]
    pub fn write_raw(&mut self, data: &[u8]) -> Result<(), String> {
        if data.is_empty() {
            return Ok(());
        }
        let enc = self
            .encoder
            .as_mut()
            .ok_or_else(|| "导出文件写入器已关闭".to_string())?;
        enc.write_all(data)
            .map_err(|e| format!("写入导出文件失败: {}", e))?;
        Ok(())
    }

    #[inline]
    pub fn add_rows(&mut self, n: u64) {
        self.rows_written += n;
    }

    #[inline]
    pub fn set_rows(&mut self, n: u64) {
        self.rows_written = n;
    }

    #[inline]
    pub fn rows(&self) -> u64 {
        self.rows_written
    }

    #[inline]
    pub fn disk_bytes_so_far(&self) -> u64 {
        self.encoder
            .as_ref()
            .map(|e| e.disk_bytes_so_far())
            .unwrap_or(0)
    }

    #[cfg(test)]
    #[inline]
    pub fn tmp_path(&self) -> &Path {
        &self.tmp_path
    }

    pub fn commit(mut self) -> Result<CsvExportFileSpec, String> {
        let enc = self
            .encoder
            .take()
            .ok_or_else(|| "导出文件写入器已关闭".to_string())?;
        let (sha256, bytes) = enc
            .finish_and_sync()
            .map_err(|e| format!("刷盘同步 CSV 文件失败: {}", e))?;
        atomic_replace_file(&self.tmp_path, &self.final_path).map_err(|e| {
            let _ = fs::remove_file(&self.tmp_path);
            format!(
                "原子重命名导出文件失败 ({}): {}",
                self.final_path.display(),
                e
            )
        })?;
        let file_name = self
            .final_path
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("export.csv")
            .to_string();
        Ok(CsvExportFileSpec {
            part_idx: self.part_idx,
            file_path: self.final_path.to_string_lossy().to_string(),
            file_name,
            rows: self.rows_written,
            bytes,
            sha256,
            compression: self.compression.canonical_label().to_string(),
            encoding: self.encoding.canonical_label().to_string(),
        })
    }
}

impl Drop for AtomicCsvFileWriter {
    fn drop(&mut self) {
        if self.encoder.is_some() {
            // Close file handle FIRST so Windows permits unlinking temp file
            self.encoder = None;
            let _ = fs::remove_file(&self.tmp_path);
        }
    }
}

/// Format a single CSV cell directly into `out` (UTF-8) with zero allocations.
#[inline]
fn write_formatted_csv_cell(
    out: &mut Vec<u8>,
    cell: Option<&str>,
    num_cols: usize,
    fmt: &ExportFormat,
) {
    match cell {
        None => out.extend_from_slice(fmt.null_token.as_bytes()),
        Some(s) => {
            let raw = s.as_bytes();
            let q = fmt.quote;
            let d = fmt.delimiter;
            let esc = fmt.escape;
            let custom_esc = esc != 0 && esc != q;
            let needs_quote = q != 0
                && ((num_cols == 1 && raw.is_empty())
                    || (!fmt.null_token.is_empty() && raw == fmt.null_token.as_bytes())
                    || raw.iter().any(|&b| {
                        b == d || b == q || b == b'\n' || b == b'\r' || (custom_esc && b == esc)
                    }));
            if !needs_quote {
                out.extend_from_slice(raw);
            } else {
                out.push(q);
                for &b in raw {
                    if b == q || (custom_esc && b == esc) {
                        out.push(if esc != 0 { esc } else { q });
                    }
                    out.push(b);
                }
                out.push(q);
            }
        }
    }
}

/// Encode UTF-8 text into the target `ExportEncoding` bytes (without BOM).
pub fn encode_utf8_to_target(utf8_bytes: &[u8], encoding: ExportEncoding, dst: &mut Vec<u8>) {
    match encoding {
        ExportEncoding::Utf8 | ExportEncoding::Utf8Bom => {
            dst.extend_from_slice(utf8_bytes);
        }
        ExportEncoding::Gb18030 => {
            let s = match std::str::from_utf8(utf8_bytes) {
                Ok(v) => std::borrow::Cow::Borrowed(v),
                Err(_) => String::from_utf8_lossy(utf8_bytes),
            };
            let (cow, _, _) = GB18030.encode(&s);
            dst.extend_from_slice(&cow);
        }
        ExportEncoding::Utf16Le => {
            let s = match std::str::from_utf8(utf8_bytes) {
                Ok(v) => std::borrow::Cow::Borrowed(v),
                Err(_) => String::from_utf8_lossy(utf8_bytes),
            };
            dst.reserve(s.len().saturating_mul(2));
            for unit in s.encode_utf16() {
                dst.extend_from_slice(&unit.to_le_bytes());
            }
        }
        ExportEncoding::Utf16Be => {
            let s = match std::str::from_utf8(utf8_bytes) {
                Ok(v) => std::borrow::Cow::Borrowed(v),
                Err(_) => String::from_utf8_lossy(utf8_bytes),
            };
            dst.reserve(s.len().saturating_mul(2));
            for unit in s.encode_utf16() {
                dst.extend_from_slice(&unit.to_be_bytes());
            }
        }
    }
}

/// Build encoded header line (without BOM) from `headers` according to `fmt`.
fn encode_header_line(headers: &[String], fmt: &ExportFormat) -> Vec<u8> {
    if headers.is_empty() {
        return Vec::new();
    }
    let mut utf8_buf = Vec::with_capacity(headers.len() * 16 + 16);
    let num_cols = headers.len();
    for (i, h) in headers.iter().enumerate() {
        if i > 0 {
            utf8_buf.push(fmt.delimiter);
        }
        write_formatted_csv_cell(&mut utf8_buf, Some(h.as_str()), num_cols, fmt);
    }
    utf8_buf.extend_from_slice(fmt.line_ending);

    match fmt.encoding {
        ExportEncoding::Utf8 | ExportEncoding::Utf8Bom => utf8_buf,
        _ => {
            let mut out = Vec::with_capacity(utf8_buf.len() * 2);
            encode_utf8_to_target(&utf8_buf, fmt.encoding, &mut out);
            out
        }
    }
}

/// SIMD `memchr`-accelerated quote-aware CSV record counter for Zero-Parse `COPY TO STDOUT`.
/// Counts records at multi-GB/s without parsing columns or allocating per row, while optionally
/// capturing the raw bytes of line #1 (when PG `HEADER true` auto-discovers column headers).
pub struct FastQuoteAwareRowCounter {
    quote: u8,
    escape: u8,
    in_quote: bool,
    escaped: bool,
    line_has_content: bool,
    rows_counted: u64,
    capture_first_line: bool,
    first_line_done: bool,
    first_line_buf: Vec<u8>,
}

impl FastQuoteAwareRowCounter {
    pub fn new(quote: u8, escape: u8, capture_first_line: bool) -> Self {
        Self {
            quote,
            escape: if escape != 0 { escape } else { quote },
            in_quote: false,
            escaped: false,
            line_has_content: false,
            rows_counted: 0,
            capture_first_line,
            first_line_done: !capture_first_line,
            first_line_buf: Vec::new(),
        }
    }

    #[inline]
    pub fn push(&mut self, data: &[u8]) -> u64 {
        let before = self.rows_counted;
        let q = self.quote;
        let esc = self.escape;
        let has_custom_esc = esc != 0 && esc != q;
        let mut pos = 0usize;
        let n = data.len();

        while pos < n {
            if !self.in_quote {
                let next_rel = if q != 0 {
                    memchr::memchr2(q, b'\n', &data[pos..])
                } else {
                    memchr::memchr(b'\n', &data[pos..])
                };
                match next_rel {
                    None => {
                        let seg = &data[pos..];
                        if !self.line_has_content && seg.iter().any(|&b| b != b'\r' && b != b'\n') {
                            self.line_has_content = true;
                        }
                        if self.capture_first_line && !self.first_line_done && self.first_line_buf.len() < 65536 {
                            let take = (65536 - self.first_line_buf.len()).min(seg.len());
                            self.first_line_buf.extend_from_slice(&seg[..take]);
                        }
                        break;
                    }
                    Some(rel) => {
                        let idx = pos + rel;
                        let seg = &data[pos..idx];
                        if !self.line_has_content && seg.iter().any(|&b| b != b'\r' && b != b'\n') {
                            self.line_has_content = true;
                        }
                        if data[idx] == b'\n' {
                            if self.capture_first_line && !self.first_line_done {
                                if self.first_line_buf.len() < 65536 {
                                    let take = (65536 - self.first_line_buf.len()).min(seg.len());
                                    self.first_line_buf.extend_from_slice(&seg[..take]);
                                }
                                self.first_line_done = true;
                            }
                            if self.line_has_content {
                                self.rows_counted += 1;
                                self.line_has_content = false;
                            }
                            pos = idx + 1;
                        } else {
                            // Entered quoted section
                            if self.capture_first_line && !self.first_line_done && self.first_line_buf.len() < 65536 {
                                let take = (65536 - self.first_line_buf.len()).min(idx + 1 - pos);
                                self.first_line_buf.extend_from_slice(&data[pos..pos + take]);
                            }
                            self.line_has_content = true;
                            self.in_quote = true;
                            pos = idx + 1;
                        }
                    }
                }
            } else if self.escaped {
                if self.capture_first_line && !self.first_line_done && self.first_line_buf.len() < 65536 {
                    self.first_line_buf.push(data[pos]);
                }
                self.escaped = false;
                pos += 1;
            } else {
                let next_rel = if has_custom_esc {
                    memchr::memchr2(esc, q, &data[pos..])
                } else {
                    memchr::memchr(q, &data[pos..])
                };
                match next_rel {
                    None => {
                        if self.capture_first_line && !self.first_line_done && self.first_line_buf.len() < 65536 {
                            let take = (65536 - self.first_line_buf.len()).min(n - pos);
                            self.first_line_buf.extend_from_slice(&data[pos..pos + take]);
                        }
                        break;
                    }
                    Some(rel) => {
                        let idx = pos + rel;
                        if self.capture_first_line && !self.first_line_done && self.first_line_buf.len() < 65536 {
                            let take = (65536 - self.first_line_buf.len()).min(idx + 1 - pos);
                            self.first_line_buf.extend_from_slice(&data[pos..pos + take]);
                        }
                        if has_custom_esc && data[idx] == esc {
                            self.escaped = true;
                        } else {
                            self.in_quote = false;
                        }
                        pos = idx + 1;
                    }
                }
            }
        }
        self.rows_counted - before
    }

    pub fn finish(&mut self) -> u64 {
        if self.line_has_content {
            self.rows_counted += 1;
            self.line_has_content = false;
        }
        self.rows_counted
    }

    pub fn parse_captured_headers(&self, delim: u8, quote: u8, escape: u8) -> Vec<String> {
        if self.first_line_buf.is_empty() {
            return Vec::new();
        }
        let has_custom_esc = escape != 0 && escape != quote;
        let mut rdr = csv::ReaderBuilder::new()
            .has_headers(false)
            .delimiter(delim)
            .flexible(true)
            .quoting(quote != 0)
            .quote(if quote != 0 { quote } else { b'"' })
            .double_quote(!has_custom_esc)
            .escape(if has_custom_esc { Some(escape) } else { None })
            .from_reader(self.first_line_buf.as_slice());
        let mut rec = csv::StringRecord::new();
        if matches!(rdr.read_record(&mut rec), Ok(true)) {
            rec.iter().map(|s| s.to_string()).collect()
        } else {
            Vec::new()
        }
    }
}

/// Quote-aware raw byte chunker for multi-shard Zero-Parse `COPY TO STDOUT` (splits strictly on unquoted `\n`).
struct ZeroParseRawChunker {
    buf: Vec<u8>,
    target_bytes: usize,
    quote: u8,
    escape: u8,
    in_quote: bool,
    escaped: bool,
    line_has_content: bool,
    rows_in_buf: u64,
}

impl ZeroParseRawChunker {
    fn new(target_bytes: usize, quote: u8, escape: u8) -> Self {
        let cap = target_bytes.max(64 * 1024);
        Self {
            buf: Vec::with_capacity(cap + 65536),
            target_bytes: cap,
            quote,
            escape: if escape != 0 { escape } else { quote },
            in_quote: false,
            escaped: false,
            line_has_content: false,
            rows_in_buf: 0,
        }
    }

    fn push<F>(&mut self, data: &[u8], on_chunk: &mut F) -> Result<(), String>
    where
        F: FnMut(Vec<u8>, u64) -> Result<(), String>,
    {
        let q = self.quote;
        let esc = self.escape;
        let has_custom_esc = esc != 0 && esc != q;
        let mut pos = 0usize;
        let n = data.len();

        while pos < n {
            if !self.in_quote {
                let next_rel = if q != 0 {
                    memchr::memchr2(q, b'\n', &data[pos..])
                } else {
                    memchr::memchr(b'\n', &data[pos..])
                };
                match next_rel {
                    None => {
                        let seg = &data[pos..];
                        if !self.line_has_content && seg.iter().any(|&b| b != b'\r' && b != b'\n') {
                            self.line_has_content = true;
                        }
                        self.buf.extend_from_slice(seg);
                        break;
                    }
                    Some(rel) => {
                        let idx = pos + rel;
                        let seg = &data[pos..=idx];
                        if data[idx] == b'\n' {
                            if !self.line_has_content
                                && data[pos..idx].iter().any(|&b| b != b'\r' && b != b'\n')
                            {
                                self.line_has_content = true;
                            }
                            self.buf.extend_from_slice(seg);
                            if self.line_has_content {
                                self.rows_in_buf += 1;
                                self.line_has_content = false;
                            }
                            if self.buf.len() >= self.target_bytes && self.rows_in_buf > 0 {
                                let out = std::mem::replace(
                                    &mut self.buf,
                                    Vec::with_capacity(self.target_bytes + 65536),
                                );
                                let r = self.rows_in_buf;
                                self.rows_in_buf = 0;
                                on_chunk(out, r)?;
                            }
                            pos = idx + 1;
                        } else {
                            self.buf.extend_from_slice(seg);
                            self.line_has_content = true;
                            self.in_quote = true;
                            pos = idx + 1;
                        }
                    }
                }
            } else if self.escaped {
                self.buf.push(data[pos]);
                self.escaped = false;
                pos += 1;
            } else {
                let next_rel = if has_custom_esc {
                    memchr::memchr2(esc, q, &data[pos..])
                } else {
                    memchr::memchr(q, &data[pos..])
                };
                match next_rel {
                    None => {
                        self.buf.extend_from_slice(&data[pos..]);
                        break;
                    }
                    Some(rel) => {
                        let idx = pos + rel;
                        self.buf.extend_from_slice(&data[pos..=idx]);
                        if has_custom_esc && data[idx] == esc {
                            self.escaped = true;
                        } else {
                            self.in_quote = false;
                        }
                        pos = idx + 1;
                    }
                }
            }
        }
        Ok(())
    }

    fn finish<F>(mut self, on_chunk: &mut F) -> Result<(), String>
    where
        F: FnMut(Vec<u8>, u64) -> Result<(), String>,
    {
        if !self.buf.is_empty() {
            if self.line_has_content {
                if self.buf.last() != Some(&b'\n') {
                    self.buf.push(b'\n');
                }
                self.rows_in_buf += 1;
            }
            if self.rows_in_buf > 0 {
                on_chunk(self.buf, self.rows_in_buf)?;
            }
        }
        Ok(())
    }
}

/// Output chunk produced by multi-core transform/transcode worker threads.
struct EncodedCsvChunk {
    seq: u64,
    bytes: Vec<u8>,
    rows: u64,
    /// Populated ONLY when `split_rows > 0 || row_limit > 0`; contains cumulative byte end offset of each row in `bytes`.
    row_end_offsets: Vec<usize>,
}

/// Transform a PG-CSV (`NULL '\N'`) raw chunk into target-formatted, masked, target-encoded CSV bytes.
/// Runs lock-free across `min(8, cpu_cores)` worker threads!
fn transform_pg_csv_to_export_chunk(
    seq: u64,
    pg_csv: &[u8],
    fmt: &ExportFormat,
    masker: Option<&RowMasker>,
    track_row_offsets: bool,
) -> Result<EncodedCsvChunk, String> {
    if pg_csv.is_empty() {
        return Ok(EncodedCsvChunk {
            seq,
            bytes: Vec::new(),
            rows: 0,
            row_end_offsets: Vec::new(),
        });
    }

    let mut utf8_buf = Vec::with_capacity(pg_csv.len() + 4096);
    let mut utf8_row_ends: Vec<usize> = if track_row_offsets {
        Vec::with_capacity(2048)
    } else {
        Vec::new()
    };
    let mut rows = 0u64;

    for_each_pg_csv_row_borrowed(pg_csv, |cells| {
        let num_cols = cells.len();
        for (c_idx, cell) in cells.iter().enumerate() {
            if c_idx > 0 {
                utf8_buf.push(fmt.delimiter);
            }
            match (*cell, masker) {
                (None, _) => write_formatted_csv_cell(&mut utf8_buf, None, num_cols, fmt),
                (Some(raw_s), None) => {
                    write_formatted_csv_cell(&mut utf8_buf, Some(raw_s), num_cols, fmt);
                }
                (Some(raw_s), Some(m)) => {
                    let masked = m.mask_cell_borrowed(c_idx, raw_s);
                    write_formatted_csv_cell(&mut utf8_buf, Some(masked.as_ref()), num_cols, fmt);
                }
            }
        }
        utf8_buf.extend_from_slice(fmt.line_ending);
        rows += 1;
        if track_row_offsets {
            utf8_row_ends.push(utf8_buf.len());
        }
        Ok(())
    })?;

    match fmt.encoding {
        ExportEncoding::Utf8 | ExportEncoding::Utf8Bom => Ok(EncodedCsvChunk {
            seq,
            bytes: utf8_buf,
            rows,
            row_end_offsets: utf8_row_ends,
        }),
        _ => {
            let cap = if matches!(fmt.encoding, ExportEncoding::Utf16Le | ExportEncoding::Utf16Be) {
                utf8_buf.len().saturating_mul(2)
            } else {
                utf8_buf.len() + 1024
            };
            let mut enc_out = Vec::with_capacity(cap);
            if track_row_offsets {
                let mut enc_offsets = Vec::with_capacity(utf8_row_ends.len());
                let mut prev = 0usize;
                for end in utf8_row_ends {
                    encode_utf8_to_target(&utf8_buf[prev..end], fmt.encoding, &mut enc_out);
                    enc_offsets.push(enc_out.len());
                    prev = end;
                }
                Ok(EncodedCsvChunk {
                    seq,
                    bytes: enc_out,
                    rows,
                    row_end_offsets: enc_offsets,
                })
            } else {
                encode_utf8_to_target(&utf8_buf, fmt.encoding, &mut enc_out);
                Ok(EncodedCsvChunk {
                    seq,
                    bytes: enc_out,
                    rows,
                    row_end_offsets: Vec::new(),
                })
            }
        }
    }
}

/// Manages single-file or row-split part rotation, repeating BOM + headers on every part,
/// enforcing optional `row_limit`, emitting live telemetry + per-file IPC events, and committing atomically.
struct SplittingExportWriter {
    parent_dir: PathBuf,
    base_stem: String,
    ext: String,
    fmt: ExportFormat,
    headers: Vec<String>,
    encoded_header: Vec<u8>,
    header_prepared: bool,
    active: Option<AtomicCsvFileWriter>,
    next_part_idx: usize,
    committed_files: Vec<CsvExportFileSpec>,
    total_rows: u64,
    total_disk_bytes: u64,
    last_active_disk_bytes: u64,
    emitter: Emitter,
    telemetry: Telemetry,
}

impl SplittingExportWriter {
    fn new(
        output_path: &Path,
        fmt: ExportFormat,
        initial_headers: Vec<String>,
        emitter: Emitter,
        telemetry: Telemetry,
    ) -> Self {
        let (parent_dir, base_stem, ext) =
            resolve_output_base(output_path, fmt.split_rows, fmt.overwrite_policy);
        let encoded_header = if fmt.include_header && !initial_headers.is_empty() {
            encode_header_line(&initial_headers, &fmt)
        } else {
            Vec::new()
        };
        let header_prepared = !initial_headers.is_empty();
        Self {
            parent_dir,
            base_stem,
            ext,
            fmt,
            headers: initial_headers,
            encoded_header,
            header_prepared,
            active: None,
            next_part_idx: 1,
            committed_files: Vec::new(),
            total_rows: 0,
            total_disk_bytes: 0,
            last_active_disk_bytes: 0,
            emitter,
            telemetry,
        }
    }

    fn ensure_headers(&mut self, discovered: &[String]) {
        if !self.header_prepared && !discovered.is_empty() {
            self.headers = discovered.to_vec();
            if self.fmt.include_header {
                self.encoded_header = encode_header_line(&self.headers, &self.fmt);
            }
            self.header_prepared = true;
        }
    }

    fn open_next_part(&mut self) -> Result<(), String> {
        let part_idx = self.next_part_idx;
        let path = format_part_path(
            &self.parent_dir,
            &self.base_stem,
            &self.ext,
            self.fmt.split_rows,
            part_idx,
        );
        let mut w = AtomicCsvFileWriter::create(
            path,
            part_idx,
            self.fmt.compression,
            self.fmt.encoding,
        )?;
        let bom = self.fmt.encoding.bom_bytes();
        if !bom.is_empty() {
            w.write_raw(bom)?;
        }
        if self.fmt.include_header && !self.encoded_header.is_empty() {
            w.write_raw(&self.encoded_header)?;
        }
        self.next_part_idx += 1;
        self.last_active_disk_bytes = w.disk_bytes_so_far();
        if self.last_active_disk_bytes > 0 {
            self.telemetry.add_written_bytes(self.last_active_disk_bytes);
        }
        self.active = Some(w);
        Ok(())
    }

    fn commit_active_part(&mut self) -> Result<(), String> {
        if let Some(w) = self.active.take() {
            let spec = w.commit()?;
            let delta = spec.bytes.saturating_sub(self.last_active_disk_bytes);
            if delta > 0 {
                self.telemetry.add_written_bytes(delta);
            }
            self.last_active_disk_bytes = 0;
            self.total_disk_bytes += spec.bytes;
            let count = self.telemetry.inc_files_written();
            self.emitter.emit(&json!({
                "event": "csv_export_file",
                "part_idx": spec.part_idx,
                "file_path": spec.file_path,
                "file_name": spec.file_name,
                "rows": spec.rows,
                "bytes": spec.bytes,
                "sha256": spec.sha256,
                "compression": spec.compression,
                "encoding": spec.encoding,
                "files_written": count,
            }));
            self.committed_files.push(spec);
        }
        Ok(())
    }

    /// Write an encoded chunk; returns `Ok(true)` if `row_limit` was reached and readers can stop early.
    fn write_chunk(&mut self, chunk: &EncodedCsvChunk) -> Result<bool, String> {
        if chunk.rows == 0 || chunk.bytes.is_empty() {
            return Ok(self.fmt.row_limit > 0 && self.total_rows >= self.fmt.row_limit);
        }

        if self.fmt.split_rows == 0 && self.fmt.row_limit == 0 {
            if self.active.is_none() {
                self.open_next_part()?;
            }
            let w = self.active.as_mut().expect("active writer");
            w.write_raw(&chunk.bytes)?;
            w.add_rows(chunk.rows);
            self.total_rows += chunk.rows;
            let cur_disk = w.disk_bytes_so_far();
            let disk_delta = cur_disk.saturating_sub(self.last_active_disk_bytes);
            self.last_active_disk_bytes = cur_disk;
            self.telemetry.add_written(chunk.rows, disk_delta);
            return Ok(false);
        }

        // Exact row-boundary slicing for `split_rows > 0` and/or `row_limit > 0`
        let total_in_chunk = chunk.row_end_offsets.len();
        let mut cursor_row = 0usize;
        let mut prev_byte = 0usize;

        while cursor_row < total_in_chunk {
            if self.fmt.row_limit > 0 && self.total_rows >= self.fmt.row_limit {
                return Ok(true);
            }
            if self.active.is_none() {
                self.open_next_part()?;
            }
            let avail_in_chunk = total_in_chunk - cursor_row;
            let mut take = avail_in_chunk;
            if self.fmt.row_limit > 0 {
                let rem_lim = (self.fmt.row_limit - self.total_rows) as usize;
                take = take.min(rem_lim);
            }
            if self.fmt.split_rows > 0 {
                let cur_part_rows = self.active.as_ref().map(|w| w.rows()).unwrap_or(0);
                let rem_part = (self.fmt.split_rows.saturating_sub(cur_part_rows)) as usize;
                if rem_part == 0 {
                    self.commit_active_part()?;
                    continue;
                }
                take = take.min(rem_part);
            }
            if take == 0 {
                break;
            }
            let end_row = cursor_row + take;
            let end_byte = chunk.row_end_offsets[end_row - 1];
            let slice = &chunk.bytes[prev_byte..end_byte];
            let w = self.active.as_mut().expect("active writer");
            w.write_raw(slice)?;
            w.add_rows(take as u64);
            self.total_rows += take as u64;
            let cur_disk = w.disk_bytes_so_far();
            let disk_delta = cur_disk.saturating_sub(self.last_active_disk_bytes);
            self.last_active_disk_bytes = cur_disk;
            self.telemetry.add_written(take as u64, disk_delta);

            let hit_split = self.fmt.split_rows > 0 && w.rows() >= self.fmt.split_rows;
            if hit_split {
                self.commit_active_part()?;
            }

            cursor_row = end_row;
            prev_byte = end_byte;
        }

        Ok(self.fmt.row_limit > 0 && self.total_rows >= self.fmt.row_limit)
    }

    /// Finalize active part (and guarantee at least 1 valid file even when 0 rows were exported!).
    fn finish(mut self, discovered_headers: &[String]) -> Result<(Vec<CsvExportFileSpec>, Vec<String>, u64, u64), String> {
        self.ensure_headers(discovered_headers);
        if self.active.is_none() && self.committed_files.is_empty() {
            // Zero-row export: always commit 1 valid CSV file containing BOM + header (`rows: 0`)
            self.open_next_part()?;
        }
        self.commit_active_part()?;
        Ok((
            self.committed_files,
            self.headers,
            self.total_rows,
            self.total_disk_bytes,
        ))
    }
}

fn wrap_sql_with_limit(sql: &str, row_limit: u64) -> String {
    let clean = sql.trim().trim_end_matches(';').trim();
    if row_limit == 0 {
        clean.to_string()
    } else {
        format!("SELECT * FROM ({}) AS _dog_lim LIMIT {}", clean, row_limit)
    }
}

fn build_export_shards(env: &JobEnvelope, spec: &CsvExportSpec) -> Vec<ShardSpec> {
    if !spec.source_sql.trim().is_empty() {
        let base = env.shards.first().cloned().unwrap_or_else(|| ShardSpec {
            shard_id: format!("{}::csv_sql::0", env.job_id),
            shard_idx: 0,
            label: if env.table_key.is_empty() {
                "自定义 SQL 导出".to_string()
            } else {
                env.table_key.clone()
            },
            predicate_sql: String::new(),
            partition_name: String::new(),
            partition_names: Vec::new(),
            table_sample_sql: String::new(),
            status: "pending".to_string(),
            strategy: "custom_sql".to_string(),
            archive_shard: None,
        });
        return vec![base];
    }
    let pending: Vec<ShardSpec> = env
        .shards
        .iter()
        .filter(|s| s.status != "done")
        .cloned()
        .collect();
    if !pending.is_empty() {
        return pending;
    }
    vec![ShardSpec {
        shard_id: format!("{}::csv_export::0", env.job_id),
        shard_idx: 0,
        label: if env.table_key.is_empty() {
            env.src_table.clone()
        } else {
            env.table_key.clone()
        },
        predicate_sql: String::new(),
        partition_name: String::new(),
        partition_names: Vec::new(),
        table_sample_sql: String::new(),
        status: "pending".to_string(),
        strategy: "single_stream".to_string(),
        archive_shard: None,
    }]
}

fn resolve_export_shard_sqls(
    src_fam: &DialectFamily,
    env: &JobEnvelope,
    spec: &CsvExportSpec,
    sh: &ShardSpec,
    apply_sql_limit: bool,
) -> Vec<String> {
    if !spec.source_sql.trim().is_empty() {
        let s = if apply_sql_limit && spec.row_limit > 0 {
            wrap_sql_with_limit(&spec.source_sql, spec.row_limit)
        } else {
            spec.source_sql.trim().trim_end_matches(';').trim().to_string()
        };
        return vec![s];
    }
    let eff_exprs: Vec<String> = if env.select_exprs.is_empty() {
        vec!["*".to_string()]
    } else {
        env.select_exprs.clone()
    };
    let mut sqls = resolve_shard_select_sqls(src_fam, &env.src_schema, &env.src_table, &eff_exprs, sh);
    if apply_sql_limit && spec.row_limit > 0 && sqls.len() == 1 {
        sqls[0] = wrap_sql_with_limit(&sqls[0], spec.row_limit);
    }
    sqls
}

/// Parse first line of a PG-CSV (`NULL '\N'`) chunk as headers, returning `(headers, rest_slice)`.
fn peel_first_pg_csv_row(data: &[u8]) -> (Vec<String>, &[u8]) {
    let mut i = 0usize;
    let n = data.len();
    let mut in_quote = false;
    while i < n {
        let b = data[i];
        if in_quote {
            if b == b'"' {
                if i + 1 < n && data[i + 1] == b'"' {
                    i += 2;
                    continue;
                }
                in_quote = false;
            }
            i += 1;
        } else if b == b'"' {
            in_quote = true;
            i += 1;
        } else if b == b'\n' {
            let line_end = i;
            let next_start = i + 1;
            let mut hdrs = Vec::new();
            let _ = for_each_pg_csv_row_borrowed(&data[..line_end], |cells| {
                hdrs = cells.iter().map(|c| c.unwrap_or("").to_string()).collect();
                Ok(())
            });
            return (hdrs, &data[next_start..]);
        } else {
            i += 1;
        }
    }
    let mut hdrs = Vec::new();
    let _ = for_each_pg_csv_row_borrowed(data, |cells| {
        hdrs = cells.iter().map(|c| c.unwrap_or("").to_string()).collect();
        Ok(())
    });
    (hdrs, &[])
}

/// Path A: Huawei DWS / PostgreSQL / openGauss Zero-Parse Direct `COPY TO STDOUT`.
#[allow(clippy::too_many_arguments)]
fn run_dws_zero_parse_copy_out(
    src_ep: &EndpointConfig,
    src_fam: &DialectFamily,
    env: &JobEnvelope,
    spec: &CsvExportSpec,
    fmt: &ExportFormat,
    initial_headers: Vec<String>,
    pending: &[ShardSpec],
    base_copy_opts: CopyOutOptions,
    emitter: &Emitter,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    diag: &DiagTracer,
) -> Result<Value, StageError> {
    let output_path = Path::new(&spec.output_path);
    let (parent_dir, base_stem, ext) =
        resolve_output_base(output_path, 0, fmt.overwrite_policy);
    let final_path = format_part_path(&parent_dir, &base_stem, &ext, 0, 1);

    let single_shard_mode = pending.len() == 1;
    let first_shard_sqls = resolve_export_shard_sqls(src_fam, env, spec, &pending[0], single_shard_mode);
    let is_single_query = single_shard_mode && first_shard_sqls.len() == 1;

    let comp_tag = if fmt.compression == ExportCompression::Gzip {
        " + Gzip 流式压缩"
    } else if fmt.compression == ExportCompression::Zstd {
        " + Zstd 压缩"
    } else {
        ""
    };
    let phase_msg = if is_single_query {
        format!("Rust DWS/PG 零解析 COPY TO STDOUT 直写中{}...", comp_tag)
    } else {
        format!(
            "Rust DWS/PG 并发零解析 COPY TO STDOUT 直写中 ({} 分片{})...",
            pending.len(),
            comp_tag
        )
    };
    telemetry.set_phase("streaming", &phase_msg);
    emitter.emit_phase("streaming", &phase_msg);

    // Per contract #8:
    // If `include_header` and `headers` is non-empty -> write BOM + formatted headers directly and pass HEADER false to PG!
    // Only pass HEADER true to PG when `include_header` is true, `headers` is empty, and single query.
    let write_header_ourselves = fmt.include_header && !initial_headers.is_empty();
    let pg_emits_header = fmt.include_header && initial_headers.is_empty() && is_single_query;

    let mut writer = AtomicCsvFileWriter::create(
        final_path,
        1,
        fmt.compression,
        fmt.encoding,
    )
    .map_err(|e| StageError::new("csv_write", "", e))?;

    let bom = fmt.encoding.bom_bytes();
    if !bom.is_empty() {
        writer
            .write_raw(bom)
            .map_err(|e| StageError::new("csv_write", "", e))?;
    }
    if write_header_ourselves {
        let hdr_bytes = encode_header_line(&initial_headers, fmt);
        writer
            .write_raw(&hdr_bytes)
            .map_err(|e| StageError::new("csv_write", "", e))?;
    }

    let mut sql_proofs: Vec<String> = Vec::new();
    let mut final_headers = initial_headers;
    let mut last_disk_bytes = writer.disk_bytes_so_far();
    if last_disk_bytes > 0 {
        telemetry.add_written_bytes(last_disk_bytes);
    }

    if is_single_query {
        let sh = &pending[0];
        let sel_sql = &first_shard_sqls[0];
        let t0 = Instant::now();
        emitter.emit_shard_update(sh, "running", 0, 0, 0, "");
        let sm = ShardMetrics::from_shard(sh);
        if diag.is_enabled() {
            sm.set_sql_preview(sel_sql, diag.capture_sql());
        }

        let mut copy_opts = base_copy_opts;
        copy_opts.header = pg_emits_header;

        let mut conn = PgConn::connect_with_slot(src_ep, 60, true, 0)
            .map_err(|e| StageError::new("extract", sel_sql.clone(), e))?;
        let hook_id = conn.register_cancel(cancel);

        telemetry.inc_readers();
        telemetry.inc_writers();

        let mut counter = FastQuoteAwareRowCounter::new(
            copy_opts.quote,
            copy_opts.escape,
            pg_emits_header,
        );
        let mut live_header_seen = !pg_emits_header;

        let copy_res = conn.stream_copy_out_with_opts(sel_sql, &copy_opts, cancel, |raw| {
            let mut delta_rows = counter.push(raw);
            if !live_header_seen && delta_rows > 0 {
                delta_rows -= 1;
                live_header_seen = true;
            }
            writer.write_raw(raw)?;
            let raw_len = raw.len() as u64;
            telemetry.add_read(delta_rows, raw_len);
            let cur_disk = writer.disk_bytes_so_far();
            let disk_delta = cur_disk.saturating_sub(last_disk_bytes);
            last_disk_bytes = cur_disk;
            telemetry.add_written(delta_rows, disk_delta);
            Ok(())
        });

        telemetry.dec_writers();
        telemetry.dec_readers();
        cancel.unregister_hook(hook_id);

        let elapsed = t0.elapsed().as_millis() as u64;
        let res = match copy_res {
            Ok(r) => r,
            Err(e) => {
                // Drop uncommitted writer immediately -> deletes `.tmp.<pid>`!
                drop(writer);
                if cancel.is_aborted() {
                    emitter.emit_shard_update(sh, "pending", 0, 0, elapsed, "");
                    return Err(StageError::new("extract", sel_sql.clone(), "任务已强行中止"));
                }
                emitter.emit_shard_update_with_diag(sh, "failed", 0, 0, elapsed, &e, "extract", sel_sql);
                return Err(StageError::new("extract", sel_sql.clone(), e));
            }
        };

        sql_proofs.push(res.sql_used.clone());
        if pg_emits_header && final_headers.is_empty() {
            if !res.discovered_headers.is_empty() {
                final_headers = res.discovered_headers;
            } else {
                final_headers = counter.parse_captured_headers(
                    copy_opts.delimiter,
                    copy_opts.quote,
                    copy_opts.escape,
                );
            }
        }
        let total_lines = counter.finish();
        let counted_data_rows = if pg_emits_header {
            total_lines.saturating_sub(1)
        } else {
            total_lines
        };
        let exact_rows = res.command_rows.unwrap_or(counted_data_rows);
        writer.set_rows(exact_rows);

        let committed = writer
            .commit()
            .map_err(|e| StageError::new("csv_write", sel_sql.clone(), e))?;
        let final_delta = committed.bytes.saturating_sub(last_disk_bytes);
        if final_delta > 0 {
            telemetry.add_written_bytes(final_delta);
        }
        let files_cnt = telemetry.inc_files_written();
        emitter.emit(&json!({
            "event": "csv_export_file",
            "part_idx": committed.part_idx,
            "file_path": committed.file_path,
            "file_name": committed.file_name,
            "rows": committed.rows,
            "bytes": committed.bytes,
            "sha256": committed.sha256,
            "compression": committed.compression,
            "encoding": committed.encoding,
            "files_written": files_cnt,
        }));
        emitter.emit_shard_update(sh, "done", committed.rows, committed.bytes, elapsed, "");
        if diag.is_enabled() {
            if res.read_mode == "select_stream" {
                sm.add_note("COPY TO STDOUT 降级 SELECT 流");
            }
            diag.record_shard_profile(sm.to_profile_json(
                &env.table_key,
                "done",
                committed.rows,
                committed.bytes,
                elapsed,
                "",
            ));
        }

        return Ok(json!({
            "event": "done",
            "ok": true,
            "job_mode": "csv_export",
            "route_mode": "dws_zero_parse_copy_out",
            "rows_done": committed.rows,
            "rows_written": committed.rows,
            "bytes_done": committed.bytes,
            "bytes_written": committed.bytes,
            "rows_read": telemetry.rows_read().max(committed.rows),
            "bytes_read": telemetry.bytes_read(),
            "files_written": 1,
            "headers": final_headers,
            "exported_files": [committed],
            "done_shards": 1,
            "failed_shards": 0,
            "sql_proofs": sql_proofs,
            "errors": [],
            "error_details": [],
            "archive_shards": [],
            "elapsed_ms": telemetry.elapsed_ms(),
        }));
    }

    // Multi-shard Zero-Parse parallel `COPY TO STDOUT` readers -> single sequential file writer!
    let eff_readers = env
        .perf
        .reader_concurrency
        .clamp(1, 16)
        .min(pending.len().max(1));
    let chunk_bytes = env.perf.chunk_bytes_mb.clamp(1, 16) * 1024 * 1024;
    let (sh_tx, sh_rx) = bounded::<ShardSpec>(pending.len().max(1));
    for sh in pending {
        let _ = sh_tx.send(sh.clone());
    }
    drop(sh_tx);

    let (chunk_tx, chunk_rx) = bounded::<(Vec<u8>, u64)>(eff_readers * 2);
    let shard_cancel = CancelCoordinator::new();
    let failed_flag = Arc::new(AtomicBool::new(false));
    let errors: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let error_details: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let proofs_arc: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let done_shards = Arc::new(AtomicU64::new(0));
    let failed_shards = Arc::new(AtomicU64::new(0));

    let mut copy_opts = base_copy_opts;
    copy_opts.header = false;

    let mut reader_handles = Vec::with_capacity(eff_readers);
    for r_idx in 0..eff_readers {
        let srx = sh_rx.clone();
        let ctx_tx = chunk_tx.clone();
        let src_ep_c = src_ep.clone();
        let src_fam_c = src_fam.clone();
        let env_c = env.clone();
        let spec_c = spec.clone();
        let opts_c = copy_opts.clone();
        let cancel_c = cancel.clone();
        let sc_c = shard_cancel.clone();
        let ff_c = failed_flag.clone();
        let tele_c = telemetry.clone();
        let emit_c = emitter.clone();
        let errs_c = errors.clone();
        let edets_c = error_details.clone();
        let proofs_c = proofs_arc.clone();
        let d_sh = done_shards.clone();
        let f_sh = failed_shards.clone();

        reader_handles.push(thread::spawn(move || {
            tele_c.inc_readers();
            while let Ok(sh) = srx.recv() {
                if cancel_c.is_aborted() || sc_c.is_aborted() || ff_c.load(Ordering::SeqCst) {
                    break;
                }
                let t0 = Instant::now();
                let sel_sqls = resolve_export_shard_sqls(&src_fam_c, &env_c, &spec_c, &sh, false);
                emit_c.emit_shard_update(&sh, "running", 0, 0, 0, "");

                let sh_res: Result<(u64, u64), (String, String)> = (|| {
                    let first_s = sel_sqls.first().cloned().unwrap_or_default();
                    let mut conn = PgConn::connect_with_slot(&src_ep_c, 60, true, r_idx)
                        .map_err(|e| (first_s.clone(), e))?;
                    let h1 = conn.register_cancel(&cancel_c);
                    let h2 = conn.register_cancel(&sc_c);
                    let mut chunker = ZeroParseRawChunker::new(chunk_bytes, opts_c.quote, opts_c.escape);
                    let mut sh_rows = 0u64;
                    let mut sh_bytes = 0u64;
                    let mut last_sql = first_s;

                    let loop_r = (|| -> Result<(), (String, String)> {
                        for sel_sql in &sel_sqls {
                            last_sql = sel_sql.clone();
                            let c_res = conn
                                .stream_copy_out_with_opts(sel_sql, &opts_c, &cancel_c, |raw| {
                                    if sc_c.is_aborted() || ff_c.load(Ordering::SeqCst) {
                                        return Err("写出通道已中止".to_string());
                                    }
                                    sh_bytes += raw.len() as u64;
                                    tele_c.add_read_bytes(raw.len() as u64);
                                    chunker.push(raw, &mut |bytes, rows| {
                                        sh_rows += rows;
                                        tele_c.add_read_rows(rows);
                                        ctx_tx
                                            .send((bytes, rows))
                                            .map_err(|_| "写出通道已关闭".to_string())
                                    })
                                })
                                .map_err(|e| (sel_sql.clone(), e))?;
                            if let Ok(mut ps) = proofs_c.lock() {
                                if ps.len() < 16 {
                                    ps.push(c_res.sql_used);
                                }
                            }
                        }
                        chunker
                            .finish(&mut |bytes, rows| {
                                sh_rows += rows;
                                tele_c.add_read_rows(rows);
                                ctx_tx
                                    .send((bytes, rows))
                                    .map_err(|_| "写出通道已关闭".to_string())
                            })
                            .map_err(|e| (last_sql, e))
                    })();

                    sc_c.unregister_hook(h2);
                    cancel_c.unregister_hook(h1);
                    loop_r?;
                    Ok((sh_rows, sh_bytes))
                })();

                let elapsed = t0.elapsed().as_millis() as u64;
                match sh_res {
                    Ok((r, b)) => {
                        d_sh.fetch_add(1, Ordering::Relaxed);
                        emit_c.emit_shard_update(&sh, "done", r, b, elapsed, "");
                    }
                    Err((sql, msg)) => {
                        if cancel_c.is_aborted() {
                            emit_c.emit_shard_update(&sh, "pending", 0, 0, elapsed, "");
                            break;
                        }
                        f_sh.fetch_add(1, Ordering::Relaxed);
                        ff_c.store(true, Ordering::SeqCst);
                        sc_c.request_abort();
                        if let Ok(mut es) = errs_c.lock() {
                            es.push(format!("{}: {}", sh.label, msg));
                        }
                        if let Ok(mut dets) = edets_c.lock() {
                            dets.push(json!({
                                "shard_id": sh.shard_id,
                                "shard_idx": sh.shard_idx,
                                "label": sh.label,
                                "stage": "extract",
                                "sql": sql,
                                "message": msg,
                                "rows_done": 0,
                                "elapsed_ms": elapsed,
                            }));
                        }
                        emit_c.emit_shard_update_with_diag(&sh, "failed", 0, 0, elapsed, &msg, "extract", &sql);
                        break;
                    }
                }
            }
            tele_c.dec_readers();
        }));
    }
    drop(chunk_tx);

    telemetry.inc_writers();
    let mut write_err: Option<String> = None;
    let mut total_rows_written = 0u64;
    while let Ok((bytes, rows)) = chunk_rx.recv() {
        if cancel.is_aborted() {
            write_err = Some("任务已强行中止".to_string());
            shard_cancel.request_abort();
            break;
        }
        if failed_flag.load(Ordering::SeqCst) {
            break;
        }
        if let Err(e) = writer.write_raw(&bytes) {
            write_err = Some(e);
            failed_flag.store(true, Ordering::SeqCst);
            shard_cancel.request_abort();
            break;
        }
        writer.add_rows(rows);
        total_rows_written += rows;
        let cur_disk = writer.disk_bytes_so_far();
        let disk_delta = cur_disk.saturating_sub(last_disk_bytes);
        last_disk_bytes = cur_disk;
        telemetry.add_written(rows, disk_delta);
    }
    telemetry.dec_writers();
    drop(chunk_rx);
    for h in reader_handles {
        let _ = h.join();
    }

    if let Some(e) = write_err {
        drop(writer);
        return Err(StageError::new("csv_write", "", e));
    }
    let final_errors = errors.lock().map(|g| g.clone()).unwrap_or_default();
    let final_err_details = error_details.lock().map(|g| g.clone()).unwrap_or_default();
    let final_proofs = proofs_arc.lock().map(|g| g.clone()).unwrap_or_default();

    if !final_errors.is_empty() || cancel.is_aborted() {
        drop(writer);
        return Ok(json!({
            "event": "done",
            "ok": false,
            "job_mode": "csv_export",
            "route_mode": "dws_zero_parse_copy_out",
            "rows_done": 0,
            "rows_written": 0,
            "bytes_done": 0,
            "bytes_written": 0,
            "rows_read": telemetry.rows_read(),
            "bytes_read": telemetry.bytes_read(),
            "files_written": 0,
            "headers": final_headers,
            "exported_files": [],
            "done_shards": done_shards.load(Ordering::Relaxed),
            "failed_shards": failed_shards.load(Ordering::Relaxed).max(1),
            "sql_proofs": final_proofs,
            "errors": final_errors,
            "error_details": final_err_details,
            "archive_shards": [],
            "elapsed_ms": telemetry.elapsed_ms(),
        }));
    }

    writer.set_rows(total_rows_written);
    let committed = writer
        .commit()
        .map_err(|e| StageError::new("csv_write", "", e))?;
    let files_cnt = telemetry.inc_files_written();
    emitter.emit(&json!({
        "event": "csv_export_file",
        "part_idx": committed.part_idx,
        "file_path": committed.file_path,
        "file_name": committed.file_name,
        "rows": committed.rows,
        "bytes": committed.bytes,
        "sha256": committed.sha256,
        "compression": committed.compression,
        "encoding": committed.encoding,
        "files_written": files_cnt,
    }));

    Ok(json!({
        "event": "done",
        "ok": true,
        "job_mode": "csv_export",
        "route_mode": "dws_zero_parse_copy_out",
        "rows_done": committed.rows,
        "rows_written": committed.rows,
        "bytes_done": committed.bytes,
        "bytes_written": committed.bytes,
        "rows_read": telemetry.rows_read().max(committed.rows),
        "bytes_read": telemetry.bytes_read(),
        "files_written": 1,
        "headers": final_headers,
        "exported_files": [committed],
        "done_shards": done_shards.load(Ordering::Relaxed),
        "failed_shards": 0,
        "sql_proofs": final_proofs,
        "errors": [],
        "error_details": [],
        "archive_shards": [],
        "elapsed_ms": telemetry.elapsed_ms(),
    }))
}

/// Path B / Multi-dialect Multi-Core Streaming CSV Export:
/// Supports DWS/PG transcode+mask+split, Inceptor HS2-V6+ columnar, MySQL/OceanBase/TiDB/Doris, and SQLite.
#[allow(clippy::too_many_arguments)]
fn run_multicore_csv_export(
    src_ep: &EndpointConfig,
    src_fam: &DialectFamily,
    route_mode: &'static str,
    env: &JobEnvelope,
    spec: &CsvExportSpec,
    fmt: ExportFormat,
    initial_headers: Vec<String>,
    masker: Option<RowMasker>,
    pending: &[ShardSpec],
    emitter: &Emitter,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    diag: &DiagTracer,
) -> Result<Value, StageError> {
    let chunk_bytes = env.perf.chunk_bytes_mb.clamp(1, 16) * 1024 * 1024;
    let batch_size = env.perf.batch_size.clamp(2_000, 50_000);
    let eff_readers = match src_fam {
        DialectFamily::Sqlite => 1,
        _ if fmt.include_header && initial_headers.is_empty() => 1,
        _ => env
            .perf
            .reader_concurrency
            .clamp(1, 16)
            .min(pending.len().max(1)),
    };
    let cpu_cnt = thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4);
    let transform_workers = cpu_cnt.clamp(2, 8);
    let preserve_order = pending.len() == 1;
    let track_offsets = fmt.split_rows > 0 || fmt.row_limit > 0;
    let need_discover_headers = fmt.include_header && initial_headers.is_empty();

    let phase_msg = match src_fam {
        DialectFamily::PgDws(_) => format!(
            "Rust DWS/PG 多核转码导出中 ({} / {} 核)...",
            fmt.encoding.canonical_label().to_uppercase(),
            transform_workers
        ),
        DialectFamily::Inceptor => format!(
            "Rust Inceptor HS2 列式极速导出中 ({} 路读 · {} 核编码)...",
            eff_readers, transform_workers
        ),
        DialectFamily::Mysql | DialectFamily::Doris => format!(
            "Rust MySQL 家族流式导出中 ({} 路读)...",
            eff_readers
        ),
        DialectFamily::Sqlite => "Rust SQLite 零拷贝流式导出中...".to_string(),
    };
    telemetry.set_phase("streaming", &phase_msg);
    emitter.emit_phase("streaming", &phase_msg);

    let inceptor_src_pool: Option<Arc<InceptorConnPool>> =
        if matches!(src_fam, DialectFamily::Inceptor) {
            Some(Arc::new(InceptorConnPool::new(
                src_ep.clone(),
                60,
                eff_readers.clamp(1, 16),
            )))
        } else {
            None
        };

    let (sh_tx, sh_rx) = bounded::<ShardSpec>(pending.len().max(1));
    for sh in pending {
        let _ = sh_tx.send(sh.clone());
    }
    drop(sh_tx);

    let (raw_tx, raw_rx) = bounded::<(u64, Vec<u8>)>((transform_workers * 2).clamp(4, 16));
    let (out_tx, out_rx) = bounded::<EncodedCsvChunk>((transform_workers * 2).clamp(4, 16));

    let shared_headers: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(initial_headers.clone()));
    let seq_counter = Arc::new(AtomicU64::new(0));
    let stop_readers = CancelCoordinator::new();
    let limit_reached = Arc::new(AtomicBool::new(false));
    let failed_flag = Arc::new(AtomicBool::new(false));
    let errors: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let error_details: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let proofs_arc: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let done_shards = Arc::new(AtomicU64::new(0));
    let failed_shards = Arc::new(AtomicU64::new(0));

    // Spawn multi-core transform + masking + CSV formatting + transcoding workers
    let mut worker_handles = Vec::with_capacity(transform_workers);
    let fmt_arc = Arc::new(fmt.clone());
    for _ in 0..transform_workers {
        let rx = raw_rx.clone();
        let tx = out_tx.clone();
        let fmt_w = fmt_arc.clone();
        let m_w = masker.clone();
        let cancel_w = cancel.clone();
        let sr_w = stop_readers.clone();
        let lr_w = limit_reached.clone();
        let ff_w = failed_flag.clone();
        let errs_w = errors.clone();
        let edets_w = error_details.clone();
        worker_handles.push(thread::spawn(move || {
            while let Ok((seq, raw_bytes)) = rx.recv() {
                if cancel_w.is_aborted() || ff_w.load(Ordering::SeqCst) || lr_w.load(Ordering::SeqCst) {
                    break;
                }
                match transform_pg_csv_to_export_chunk(seq, &raw_bytes, &fmt_w, m_w.as_ref(), track_offsets) {
                    Ok(enc_chunk) => {
                        if tx.send(enc_chunk).is_err() {
                            break;
                        }
                    }
                    Err(e) => {
                        ff_w.store(true, Ordering::SeqCst);
                        sr_w.request_abort();
                        if let Ok(mut es) = errs_w.lock() {
                            es.push(e.clone());
                        }
                        if let Ok(mut dets) = edets_w.lock() {
                            dets.push(json!({
                                "stage": "transform",
                                "sql": "",
                                "message": e,
                                "rows_done": 0,
                                "elapsed_ms": 0,
                            }));
                        }
                        break;
                    }
                }
            }
        }));
    }
    drop(raw_rx);
    drop(out_tx);

    // Spawn source reader thread(s)
    let single_shard = pending.len() == 1;
    let mut reader_handles = Vec::with_capacity(eff_readers);
    for r_idx in 0..eff_readers {
        let srx = sh_rx.clone();
        let rtx = raw_tx.clone();
        let src_ep_c = src_ep.clone();
        let src_fam_c = src_fam.clone();
        let inc_pool_c = inceptor_src_pool.clone();
        let env_c = env.clone();
        let spec_c = spec.clone();
        let seq_c = seq_counter.clone();
        let hdrs_c = shared_headers.clone();
        let cancel_c = cancel.clone();
        let sr_c = stop_readers.clone();
        let lr_c = limit_reached.clone();
        let ff_c = failed_flag.clone();
        let tele_c = telemetry.clone();
        let emit_c = emitter.clone();
        let diag_c = diag.clone();
        let errs_c = errors.clone();
        let edets_c = error_details.clone();
        let proofs_c = proofs_arc.clone();
        let d_sh = done_shards.clone();
        let f_sh = failed_shards.clone();

        reader_handles.push(thread::spawn(move || {
            tele_c.inc_readers();
            while let Ok(sh) = srx.recv() {
                if cancel_c.is_aborted() || ff_c.load(Ordering::SeqCst) || lr_c.load(Ordering::SeqCst) {
                    break;
                }
                let t0 = Instant::now();
                let sel_sqls = resolve_export_shard_sqls(&src_fam_c, &env_c, &spec_c, &sh, single_shard);
                let sm = ShardMetrics::from_shard(&sh);
                if diag_c.is_enabled() {
                    if let Some(s0) = sel_sqls.first() {
                        sm.set_sql_preview(s0, diag_c.capture_sql());
                    }
                }
                if let Ok(mut ps) = proofs_c.lock() {
                    for s in &sel_sqls {
                        if ps.len() >= 16 {
                            break;
                        }
                        ps.push(s.clone());
                    }
                }
                emit_c.emit_shard_update(&sh, "running", 0, 0, 0, "");

                let set_discovered_headers = |cols: Vec<String>| {
                    if cols.is_empty() {
                        return;
                    }
                    if let Ok(mut g) = hdrs_c.lock() {
                        if g.is_empty() {
                            *g = cols;
                        }
                    }
                };

                let mut sh_rows = 0u64;
                let mut sh_bytes = 0u64;
                let send_chunk = |bytes: Vec<u8>, rows: u64, sh_r: &mut u64, sh_b: &mut u64| -> Result<(), String> {
                    if bytes.is_empty() {
                        return Ok(());
                    }
                    if lr_c.load(Ordering::SeqCst) {
                        return Err("__LIMIT_REACHED__".to_string());
                    }
                    if ff_c.load(Ordering::SeqCst) || sr_c.is_aborted() {
                        return Err("__STOPPED__".to_string());
                    }
                    let blen = bytes.len() as u64;
                    *sh_r += rows;
                    *sh_b += blen;
                    tele_c.add_read(rows, blen);
                    let seq = seq_c.fetch_add(1, Ordering::Relaxed);
                    rtx.send((seq, bytes)).map_err(|_| {
                        if lr_c.load(Ordering::SeqCst) {
                            "__LIMIT_REACHED__".to_string()
                        } else {
                            "__STOPPED__".to_string()
                        }
                    })
                };

                let read_res: Result<(), (String, String)> = match &src_fam_c {
                    DialectFamily::PgDws(_) => {
                        let first_s = sel_sqls.first().cloned().unwrap_or_default();
                        match PgConn::connect_with_slot(&src_ep_c, 60, true, r_idx) {
                            Err(e) => Err((first_s, e)),
                            Ok(mut conn) => {
                                let h1 = conn.register_cancel(&cancel_c);
                                let h2 = conn.register_cancel(&sr_c);
                                let ask_hdr = need_discover_headers && sh.shard_idx == 0;
                                let mut peel_hdr_pending = ask_hdr;
                                let opts = CopyOutOptions {
                                    header: ask_hdr,
                                    delimiter: b',',
                                    quote: b'"',
                                    escape: b'"',
                                    null_str: "\\N".to_string(),
                                    encoding: "UTF8".to_string(),
                                };
                                let mut splitter = CsvChunkSplitter::new(chunk_bytes);
                                let mut cur_sql = first_s;
                                let mut r_out: Result<(), (String, String)> = Ok(());
                                for sel_sql in &sel_sqls {
                                    cur_sql = sel_sql.clone();
                                    let res = conn.stream_copy_out_with_opts(
                                        sel_sql,
                                        &opts,
                                        &cancel_c,
                                        |raw| {
                                            if lr_c.load(Ordering::SeqCst) {
                                                return Err("__LIMIT_REACHED__".to_string());
                                            }
                                            splitter.push(raw, |bytes, rows| {
                                                if peel_hdr_pending {
                                                    peel_hdr_pending = false;
                                                    let (hdrs, rest) = peel_first_pg_csv_row(&bytes);
                                                    set_discovered_headers(hdrs);
                                                    let rest_rows = rows.saturating_sub(1);
                                                    if !rest.is_empty() && rest_rows > 0 {
                                                        send_chunk(rest.to_vec(), rest_rows, &mut sh_rows, &mut sh_bytes)?;
                                                    }
                                                    return Ok(());
                                                }
                                                send_chunk(bytes, rows, &mut sh_rows, &mut sh_bytes)
                                            })
                                        },
                                    );
                                    match res {
                                        Ok(cr) => {
                                            if !cr.discovered_headers.is_empty() {
                                                set_discovered_headers(cr.discovered_headers);
                                            }
                                        }
                                        Err(e) => {
                                            r_out = Err((sel_sql.clone(), e));
                                            break;
                                        }
                                    }
                                }
                                if r_out.is_ok() {
                                    if let Err(e) = splitter.finish(|bytes, rows| {
                                        if peel_hdr_pending {
                                            peel_hdr_pending = false;
                                            let (hdrs, rest) = peel_first_pg_csv_row(&bytes);
                                            set_discovered_headers(hdrs);
                                            let rest_rows = rows.saturating_sub(1);
                                            if !rest.is_empty() && rest_rows > 0 {
                                                send_chunk(rest.to_vec(), rest_rows, &mut sh_rows, &mut sh_bytes)?;
                                            }
                                            return Ok(());
                                        }
                                        send_chunk(bytes, rows, &mut sh_rows, &mut sh_bytes)
                                    }) {
                                        r_out = Err((cur_sql, e));
                                    }
                                }
                                sr_c.unregister_hook(h2);
                                cancel_c.unregister_hook(h1);
                                r_out
                            }
                        }
                    }
                    DialectFamily::Inceptor => {
                        let first_s = sel_sqls.first().cloned().unwrap_or_default();
                        let conn_setup = match inc_pool_c.as_deref() {
                            Some(p) => p
                                .checkout_with_stats(&cancel_c)
                                .map(|(c, _, _, _)| (Some(c), None)),
                            None => InceptorConn::connect_with_slot(&src_ep_c, 60, r_idx)
                                .map(|c| (None, Some(c))),
                        };
                        match conn_setup {
                            Err(e) => Err((first_s, e)),
                            Ok((mut p_opt, mut standalone)) => {
                                let res = {
                                    let conn: &mut InceptorConn = match (&mut p_opt, &mut standalone) {
                                        (Some(p), _) => p.get_mut(),
                                        (_, Some(c)) => c,
                                        _ => unreachable!(),
                                    };
                                    if diag_c.is_enabled() {
                                        conn.set_diag(diag_c.clone(), sm.clone());
                                    }
                                    let h1 = conn.register_cancel(&cancel_c);
                                    let h2 = conn.register_cancel(&sr_c);
                                    let mut r_out: Result<(), (String, String)> = Ok(());
                                    for sel_sql in &sel_sqls {
                                        let discover = need_discover_headers && sh.shard_idx == 0;
                                        let qr = conn.stream_query_to_csv_with_headers(
                                            sel_sql,
                                            batch_size,
                                            chunk_bytes,
                                            1,
                                            false,
                                            discover,
                                            &cancel_c,
                                            &set_discovered_headers,
                                            |bytes, rows| send_chunk(bytes, rows, &mut sh_rows, &mut sh_bytes),
                                        );
                                        if let Err(e) = qr {
                                            r_out = Err((sel_sql.clone(), e));
                                            break;
                                        }
                                    }
                                    conn.clear_diag();
                                    sr_c.unregister_hook(h2);
                                    cancel_c.unregister_hook(h1);
                                    r_out
                                };
                                if res.is_err() || cancel_c.is_aborted() || sr_c.is_aborted() {
                                    if let Some(ref mut p) = p_opt {
                                        p.mark_poisoned();
                                    }
                                }
                                res
                            }
                        }
                    }
                    DialectFamily::Mysql | DialectFamily::Doris => {
                        let first_s = sel_sqls.first().cloned().unwrap_or_default();
                        match open_mysql_conn(&src_ep_c, true) {
                            Err(e) => Err((first_s, e)),
                            Ok(mut conn) => {
                                let h1 = register_mysql_cancel(&conn, &src_ep_c, &cancel_c);
                                let h2 = register_mysql_cancel(&conn, &src_ep_c, &sr_c);
                                let mut r_out: Result<(), (String, String)> = Ok(());
                                for sel_sql in &sel_sqls {
                                    if let Err(e) = stream_mysql_to_csv_with_headers(
                                        &mut conn,
                                        sel_sql,
                                        chunk_bytes,
                                        &cancel_c,
                                        &set_discovered_headers,
                                        |bytes, rows| send_chunk(bytes, rows, &mut sh_rows, &mut sh_bytes),
                                    ) {
                                        r_out = Err((sel_sql.clone(), e));
                                        break;
                                    }
                                }
                                sr_c.unregister_hook(h2);
                                cancel_c.unregister_hook(h1);
                                r_out
                            }
                        }
                    }
                    DialectFamily::Sqlite => {
                        let first_s = sel_sqls.first().cloned().unwrap_or_default();
                        match open_sqlite_readonly(&src_ep_c) {
                            Err(e) => Err((first_s, e)),
                            Ok(conn) => {
                                let h1 = register_sqlite_cancel(&conn, &cancel_c);
                                let h2 = register_sqlite_cancel(&conn, &sr_c);
                                let mut r_out: Result<(), (String, String)> = Ok(());
                                for sel_sql in &sel_sqls {
                                    if let Err(e) = stream_sqlite_to_csv_with_headers(
                                        &conn,
                                        sel_sql,
                                        chunk_bytes,
                                        &cancel_c,
                                        &set_discovered_headers,
                                        |bytes, rows| send_chunk(bytes, rows, &mut sh_rows, &mut sh_bytes),
                                    ) {
                                        r_out = Err((sel_sql.clone(), e));
                                        break;
                                    }
                                }
                                sr_c.unregister_hook(h2);
                                cancel_c.unregister_hook(h1);
                                r_out
                            }
                        }
                    }
                };

                let elapsed = t0.elapsed().as_millis() as u64;
                match read_res {
                    Ok(()) => {
                        d_sh.fetch_add(1, Ordering::Relaxed);
                        emit_c.emit_shard_update(&sh, "done", sh_rows, sh_bytes, elapsed, "");
                    }
                    Err((_, ref msg)) if msg == "__LIMIT_REACHED__" || lr_c.load(Ordering::SeqCst) => {
                        d_sh.fetch_add(1, Ordering::Relaxed);
                        emit_c.emit_shard_update(&sh, "done", sh_rows, sh_bytes, elapsed, "");
                        break;
                    }
                    Err((_, ref msg)) if msg == "__STOPPED__" && ff_c.load(Ordering::SeqCst) => {
                        break;
                    }
                    Err((sql, msg)) => {
                        if cancel_c.is_aborted() {
                            emit_c.emit_shard_update(&sh, "pending", 0, 0, elapsed, "");
                            break;
                        }
                        f_sh.fetch_add(1, Ordering::Relaxed);
                        ff_c.store(true, Ordering::SeqCst);
                        sr_c.request_abort();
                        if let Ok(mut es) = errs_c.lock() {
                            es.push(format!("{}: {}", sh.label, msg));
                        }
                        if let Ok(mut dets) = edets_c.lock() {
                            dets.push(json!({
                                "shard_id": sh.shard_id,
                                "shard_idx": sh.shard_idx,
                                "label": sh.label,
                                "stage": "extract",
                                "sql": sql,
                                "message": msg,
                                "rows_done": sh_rows,
                                "elapsed_ms": elapsed,
                            }));
                        }
                        emit_c.emit_shard_update_with_diag(&sh, "failed", sh_rows, sh_bytes, elapsed, &msg, "extract", &sql);
                        break;
                    }
                }
            }
            tele_c.dec_readers();
        }));
    }
    drop(raw_tx);

    // Single disk writer thread (caller thread) preserving exact chunk order on single-shard queries
    telemetry.inc_writers();
    let mut split_writer = SplittingExportWriter::new(
        Path::new(&spec.output_path),
        fmt,
        initial_headers,
        emitter.clone(),
        telemetry.clone(),
    );
    let mut write_err: Option<String> = None;
    let mut reorder_buf: BTreeMap<u64, EncodedCsvChunk> = BTreeMap::new();
    let mut next_seq = 0u64;

    let refresh_headers = |sw: &mut SplittingExportWriter| {
        if !sw.header_prepared {
            if let Ok(g) = shared_headers.lock() {
                if !g.is_empty() {
                    sw.ensure_headers(&g);
                }
            }
        }
    };

    while let Ok(chunk) = out_rx.recv() {
        if cancel.is_aborted() {
            write_err = Some("任务已强行中止".to_string());
            stop_readers.request_abort();
            break;
        }
        if failed_flag.load(Ordering::SeqCst) {
            break;
        }
        refresh_headers(&mut split_writer);

        if preserve_order {
            reorder_buf.insert(chunk.seq, chunk);
            while let Some(ordered) = reorder_buf.remove(&next_seq) {
                next_seq += 1;
                match split_writer.write_chunk(&ordered) {
                    Ok(hit_limit) => {
                        if hit_limit {
                            limit_reached.store(true, Ordering::SeqCst);
                            stop_readers.request_abort();
                            break;
                        }
                    }
                    Err(e) => {
                        write_err = Some(e);
                        failed_flag.store(true, Ordering::SeqCst);
                        stop_readers.request_abort();
                        break;
                    }
                }
            }
            if limit_reached.load(Ordering::SeqCst) || write_err.is_some() {
                break;
            }
        } else {
            match split_writer.write_chunk(&chunk) {
                Ok(hit_limit) => {
                    if hit_limit {
                        limit_reached.store(true, Ordering::SeqCst);
                        stop_readers.request_abort();
                        break;
                    }
                }
                Err(e) => {
                    write_err = Some(e);
                    failed_flag.store(true, Ordering::SeqCst);
                    stop_readers.request_abort();
                    break;
                }
            }
        }
    }

    // Drain any remaining buffered chunks (if channel closed normally)
    if write_err.is_none() && !failed_flag.load(Ordering::SeqCst) && !cancel.is_aborted() && !limit_reached.load(Ordering::SeqCst) {
        for (_, ordered) in reorder_buf {
            match split_writer.write_chunk(&ordered) {
                Ok(hit_limit) => {
                    if hit_limit {
                        break;
                    }
                }
                Err(e) => {
                    write_err = Some(e);
                    failed_flag.store(true, Ordering::SeqCst);
                    break;
                }
            }
        }
    }

    telemetry.dec_writers();
    drop(out_rx);
    for h in reader_handles {
        let _ = h.join();
    }
    for h in worker_handles {
        let _ = h.join();
    }

    if let Some(e) = write_err {
        drop(split_writer);
        return Err(StageError::new("csv_write", "", e));
    }

    let final_errors = errors.lock().map(|g| g.clone()).unwrap_or_default();
    let final_err_details = error_details.lock().map(|g| g.clone()).unwrap_or_default();
    let final_proofs = proofs_arc.lock().map(|g| g.clone()).unwrap_or_default();

    if !final_errors.is_empty() || cancel.is_aborted() {
        drop(split_writer);
        return Ok(json!({
            "event": "done",
            "ok": false,
            "job_mode": "csv_export",
            "route_mode": route_mode,
            "rows_done": 0,
            "rows_written": 0,
            "bytes_done": 0,
            "bytes_written": 0,
            "rows_read": telemetry.rows_read(),
            "bytes_read": telemetry.bytes_read(),
            "files_written": 0,
            "headers": shared_headers.lock().map(|g| g.clone()).unwrap_or_default(),
            "exported_files": [],
            "done_shards": done_shards.load(Ordering::Relaxed),
            "failed_shards": failed_shards.load(Ordering::Relaxed).max(1),
            "sql_proofs": final_proofs,
            "errors": final_errors,
            "error_details": final_err_details,
            "archive_shards": [],
            "elapsed_ms": telemetry.elapsed_ms(),
        }));
    }

    let final_discovered = shared_headers.lock().map(|g| g.clone()).unwrap_or_default();
    let (exported_files, resolved_headers, total_rows, total_bytes) = split_writer
        .finish(&final_discovered)
        .map_err(|e| StageError::new("csv_write", "", e))?;

    Ok(json!({
        "event": "done",
        "ok": true,
        "job_mode": "csv_export",
        "route_mode": route_mode,
        "rows_done": total_rows,
        "rows_written": total_rows,
        "bytes_done": total_bytes,
        "bytes_written": total_bytes,
        "rows_read": telemetry.rows_read().max(total_rows),
        "bytes_read": telemetry.bytes_read(),
        "files_written": exported_files.len(),
        "headers": resolved_headers,
        "exported_files": exported_files,
        "done_shards": done_shards.load(Ordering::Relaxed),
        "failed_shards": 0,
        "sql_proofs": final_proofs,
        "errors": [],
        "error_details": [],
        "archive_shards": [],
        "elapsed_ms": telemetry.elapsed_ms(),
    }))
}

/// Top-level CSV Export job entry point dispatched by `pipeline::execute_job_envelope`.
pub fn run_csv_export_job(
    env: &JobEnvelope,
    emitter: &Emitter,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    diag: &DiagTracer,
) -> Result<Value, StageError> {
    let src_ep = env
        .source
        .as_ref()
        .ok_or_else(|| StageError::new("prepare", "", "csv_export 任务缺少源端配置"))?;
    let spec = env
        .csv_export
        .as_ref()
        .ok_or_else(|| StageError::new("prepare", "", "csv_export 任务缺少 csv_export 导出配置"))?;
    if spec.output_path.trim().is_empty() {
        return Err(StageError::new("prepare", "", "csv_export 任务缺少有效的 output_path 导出路径"));
    }
    if spec.source_sql.trim().is_empty() && env.src_table.trim().is_empty() {
        return Err(StageError::new("prepare", "", "csv_export 任务必须指定 src_table 或 source_sql"));
    }

    let src_fam = classify_dialect(&src_ep.db_type).map_err(|e| StageError::new("prepare", "", e))?;
    let masker = RowMasker::compile(&env.column_mappings, &env.mask_salt)
        .map_err(|e| StageError::new("transform", "", e))?;
    let fmt = ExportFormat::from_spec(spec);
    let initial_headers: Vec<String> = if !spec.headers.is_empty() {
        spec.headers.clone()
    } else {
        env.target_cols.clone()
    };
    let pending = build_export_shards(env, spec);

    let zero_parse_opts = if matches!(src_fam, DialectFamily::PgDws(_))
        && (pending.len() == 1 || !fmt.include_header || !initial_headers.is_empty())
    {
        fmt.resolve_zero_parse_copy_out_opts(
            spec.allow_zero_parse,
            masker.is_some(),
            fmt.include_header && initial_headers.is_empty() && pending.len() == 1,
        )
    } else {
        None
    };

    let route_mode: &'static str = match &src_fam {
        DialectFamily::PgDws(_) if zero_parse_opts.is_some() => "dws_zero_parse_copy_out",
        DialectFamily::PgDws(_) => "dws_transcode_copy_out",
        DialectFamily::Inceptor => "inceptor_columnar_csv_export",
        DialectFamily::Mysql | DialectFamily::Doris => "mysql_streaming_csv_export",
        DialectFamily::Sqlite => "sqlite_streaming_csv_export",
    };
    telemetry.set_route_mode(route_mode);

    if let Some(zp_opts) = zero_parse_opts {
        run_dws_zero_parse_copy_out(
            src_ep,
            &src_fam,
            env,
            spec,
            &fmt,
            initial_headers,
            &pending,
            zp_opts,
            emitter,
            cancel,
            telemetry,
            diag,
        )
    } else {
        run_multicore_csv_export(
            src_ep,
            &src_fam,
            route_mode,
            env,
            spec,
            fmt,
            initial_headers,
            masker,
            &pending,
            emitter,
            cancel,
            telemetry,
            diag,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pipeline::execute_job_envelope;
    use crate::protocol::{ColumnMappingSpec, PerfConfig};
    use flate2::read::GzDecoder;
    use std::collections::HashMap;
    use std::io::{Read, Write};
    use std::net::{TcpListener, TcpStream};

    fn test_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir()
            .join("dataog_csv_export_tests")
            .join(format!("{}_{}", std::process::id(), tag));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn sha256_bytes(b: &[u8]) -> String {
        let mut h = Sha256::new();
        h.update(b);
        let d = h.finalize();
        let mut s = String::with_capacity(64);
        for x in d {
            use std::fmt::Write as _;
            let _ = write!(&mut s, "{:02x}", x);
        }
        s
    }

    fn base_envelope(src: EndpointConfig, csv_export: CsvExportSpec) -> JobEnvelope {
        JobEnvelope {
            protocol_version: 1,
            job_id: "test_export".to_string(),
            job_mode: "csv_export".to_string(),
            table_key: "dw.orders".to_string(),
            table_slug: "dw_orders".to_string(),
            source: Some(src),
            target: None,
            src_schema: "dw".to_string(),
            src_table: "orders".to_string(),
            tgt_schema: String::new(),
            tgt_table: String::new(),
            select_exprs: vec!["\"id\"".into(), "\"name\"".into(), "\"phone\"".into(), "\"amt\"".into()],
            target_cols: vec!["id".into(), "name".into(), "phone".into(), "amt".into()],
            target_partition_keys: Vec::new(),
            target_table_columns: Vec::new(),
            column_mappings: Vec::new(),
            csv_source: None,
            csv_export: Some(csv_export),
            mask_salt: "test-salt".to_string(),
            write_mode: "append".to_string(),
            upsert_conflict_mode: "update".to_string(),
            has_physical_unique_key: None,
            truncate_method: "truncate".to_string(),
            allow_empty_delete: false,
            create_ddl: String::new(),
            delete_where_sql: String::new(),
            key_columns: Vec::new(),
            auto_create_target: false,
            is_resume: false,
            shards: Vec::new(),
            perf: PerfConfig::default(),
            archive_path: String::new(),
            archive_compression: "none".to_string(),
            diagnostic_mode: false,
            diagnostic_slow_threshold_ms: 1000,
            diagnostic_sample_interval_ms: 1000,
            diagnostic_capture_sql: true,
        }
    }

    // ---- Minimal Mock PG v3 TCP server for COPY (...) TO STDOUT tests ----
    fn pg_send_msg(sock: &mut TcpStream, tag: u8, body: &[u8]) {
        let len = (body.len() + 4) as u32;
        let mut hdr = [0u8; 5];
        hdr[0] = tag;
        hdr[1..5].copy_from_slice(&len.to_be_bytes());
        let _ = sock.write_all(&hdr);
        if !body.is_empty() {
            let _ = sock.write_all(body);
        }
    }

    fn pg_read_startup_and_auth(sock: &mut TcpStream) -> bool {
        let mut len_b = [0u8; 4];
        if sock.read_exact(&mut len_b).is_err() {
            return false;
        }
        let mut len = u32::from_be_bytes(len_b) as usize;
        if len < 8 {
            return false;
        }
        let mut rest = vec![0u8; len - 4];
        if sock.read_exact(&mut rest).is_err() {
            return false;
        }
        // Handle SSLRequest (80877103)
        if rest.len() == 4 && u32::from_be_bytes([rest[0], rest[1], rest[2], rest[3]]) == 80877103 {
            let _ = sock.write_all(b"N");
            let _ = sock.flush();
            if sock.read_exact(&mut len_b).is_err() {
                return false;
            }
            len = u32::from_be_bytes(len_b) as usize;
            if len < 4 {
                return false;
            }
            let mut rest2 = vec![0u8; len - 4];
            if sock.read_exact(&mut rest2).is_err() {
                return false;
            }
        }
        // AuthOK (R: 0) + BackendKeyData (K) + ReadyForQuery (Z: I)
        pg_send_msg(sock, b'R', &0i32.to_be_bytes());
        let mut k_body = [0u8; 8];
        k_body[0..4].copy_from_slice(&1234i32.to_be_bytes());
        k_body[4..8].copy_from_slice(&5678i32.to_be_bytes());
        pg_send_msg(sock, b'K', &k_body);
        pg_send_msg(sock, b'Z', b"I");
        let _ = sock.flush();
        true
    }

    fn spawn_mock_pg_copy_server(
        copy_payload: Vec<u8>,
        copy_row_count: u64,
        captured_sqls: Arc<Mutex<Vec<String>>>,
        max_conns: usize,
    ) -> (u16, thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            for _ in 0..max_conns {
                let Ok((mut sock, _)) = listener.accept() else {
                    break;
                };
                if !pg_read_startup_and_auth(&mut sock) {
                    continue;
                }
                loop {
                    let mut hdr = [0u8; 5];
                    if sock.read_exact(&mut hdr).is_err() {
                        break;
                    }
                    let tag = hdr[0];
                    let body_len = (u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize).saturating_sub(4);
                    let mut body = vec![0u8; body_len];
                    if body_len > 0 && sock.read_exact(&mut body).is_err() {
                        break;
                    }
                    if tag == b'X' {
                        break;
                    }
                    if tag == b'Q' {
                        let sql = String::from_utf8_lossy(&body)
                            .trim_end_matches('\0')
                            .trim()
                            .to_string();
                        if sql.to_uppercase().starts_with("SET ") {
                            pg_send_msg(&mut sock, b'C', b"SET\0");
                            pg_send_msg(&mut sock, b'Z', b"I");
                            let _ = sock.flush();
                        } else if sql.to_uppercase().starts_with("COPY ") {
                            if let Ok(mut g) = captured_sqls.lock() {
                                g.push(sql.clone());
                            }
                            // CopyOutResponse: format=0 (text/csv), ncols=4, col_fmts=[0,0,0,0]
                            let hdr_body: [u8; 11] = [0, 0, 4, 0, 0, 0, 0, 0, 0, 0, 0];
                            pg_send_msg(&mut sock, b'H', &hdr_body);
                            // Stream in 16KB CopyData frames
                            for chunk in copy_payload.chunks(16 * 1024) {
                                pg_send_msg(&mut sock, b'd', chunk);
                            }
                            pg_send_msg(&mut sock, b'c', &[]);
                            let cmd_tag = format!("COPY {}\0", copy_row_count);
                            pg_send_msg(&mut sock, b'C', cmd_tag.as_bytes());
                            pg_send_msg(&mut sock, b'Z', b"I");
                            let _ = sock.flush();
                        } else {
                            pg_send_msg(&mut sock, b'C', b"SELECT 0\0");
                            pg_send_msg(&mut sock, b'Z', b"I");
                            let _ = sock.flush();
                        }
                    }
                }
            }
        });
        (port, handle)
    }

    // ---- Minimal Mock Inceptor HS2-V6 Columnar Thrift TCP server ----
    fn thrift_write_hdr(buf: &mut Vec<u8>, ftype: u8, fid: i16) {
        buf.push(ftype);
        buf.extend_from_slice(&fid.to_be_bytes());
    }

    fn thrift_write_str(buf: &mut Vec<u8>, s: &[u8]) {
        buf.extend_from_slice(&(s.len() as u32).to_be_bytes());
        buf.extend_from_slice(s);
    }

    fn thrift_reply_frame(method: &str, seq: i32, struct_body: &[u8]) -> Vec<u8> {
        let mut msg = Vec::new();
        msg.extend_from_slice(&0x8001_0002u32.to_be_bytes()); // REPLY
        thrift_write_str(&mut msg, method.as_bytes());
        msg.extend_from_slice(&seq.to_be_bytes());
        thrift_write_hdr(&mut msg, 12, 0); // fid 0 success struct
        msg.extend_from_slice(struct_body);
        msg.push(0); // T_STOP outer
        let mut framed = Vec::with_capacity(4 + msg.len());
        framed.extend_from_slice(&(msg.len() as u32).to_be_bytes());
        framed.extend_from_slice(&msg);
        framed
    }

    fn thrift_ok_status(buf: &mut Vec<u8>) {
        thrift_write_hdr(buf, 12, 1); // TStatus fid=1
        thrift_write_hdr(buf, 8, 1); // statusCode=0 (SUCCESS)
        buf.extend_from_slice(&0i32.to_be_bytes());
        buf.push(0); // stop TStatus
    }

    fn spawn_mock_inceptor_columnar_server(total_rows: usize) -> (u16, thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            let Ok((mut sock, _)) = listener.accept() else {
                return;
            };
            // SASL PLAIN handshake: START("PLAIN") + OK(auth) -> COMPLETE
            for _ in 0..2 {
                let mut shdr = [0u8; 5];
                if sock.read_exact(&mut shdr).is_err() {
                    return;
                }
                let slen = u32::from_be_bytes([shdr[1], shdr[2], shdr[3], shdr[4]]) as usize;
                let mut sp = vec![0u8; slen];
                if slen > 0 && sock.read_exact(&mut sp).is_err() {
                    return;
                }
            }
            let _ = sock.write_all(&[5u8, 0, 0, 0, 0]); // SASL_COMPLETE
            let _ = sock.flush();

            let mut fetched = 0usize;
            loop {
                let mut lb = [0u8; 4];
                if sock.read_exact(&mut lb).is_err() {
                    break;
                }
                let flen = u32::from_be_bytes(lb) as usize;
                let mut frame = vec![0u8; flen];
                if sock.read_exact(&mut frame).is_err() {
                    break;
                }
                let name_len = u32::from_be_bytes([frame[4], frame[5], frame[6], frame[7]]) as usize;
                let method = String::from_utf8_lossy(&frame[8..8 + name_len]).to_string();
                let seq_off = 8 + name_len;
                let seq = i32::from_be_bytes([
                    frame[seq_off],
                    frame[seq_off + 1],
                    frame[seq_off + 2],
                    frame[seq_off + 3],
                ]);

                let mut body = Vec::new();
                match method.as_str() {
                    "OpenSession" => {
                        thrift_ok_status(&mut body);
                        thrift_write_hdr(&mut body, 8, 2); // protocol V6 (5)
                        body.extend_from_slice(&5i32.to_be_bytes());
                        thrift_write_hdr(&mut body, 12, 3); // sessionHandle
                        thrift_write_hdr(&mut body, 12, 1); // HandleIdentifier
                        thrift_write_hdr(&mut body, 11, 1);
                        thrift_write_str(&mut body, b"0123456789abcdef");
                        thrift_write_hdr(&mut body, 11, 2);
                        thrift_write_str(&mut body, b"fedcba9876543210");
                        body.push(0); // stop HandleIdentifier
                        body.push(0); // stop sessionHandle
                        body.push(0); // stop TOpenSessionResp
                    }
                    "ExecuteStatement" => {
                        fetched = 0;
                        thrift_ok_status(&mut body);
                        thrift_write_hdr(&mut body, 12, 2); // operationHandle
                        thrift_write_hdr(&mut body, 12, 1); // HandleIdentifier
                        thrift_write_hdr(&mut body, 11, 1);
                        thrift_write_str(&mut body, b"opguid1234567890");
                        thrift_write_hdr(&mut body, 11, 2);
                        thrift_write_str(&mut body, b"opsec12345678901");
                        body.push(0);
                        thrift_write_hdr(&mut body, 8, 2);
                        body.extend_from_slice(&0i32.to_be_bytes());
                        thrift_write_hdr(&mut body, 2, 3); // hasResultSet = true
                        body.push(1);
                        body.push(0);
                        body.push(0);
                    }
                    "GetResultSetMetadata" => {
                        thrift_ok_status(&mut body);
                        thrift_write_hdr(&mut body, 12, 2); // schema TTableSchema
                        thrift_write_hdr(&mut body, 15, 1); // columns list<TColumnDesc>
                        body.push(12); // T_STRUCT
                        body.extend_from_slice(&3u32.to_be_bytes());
                        for (pos, cname) in ["t.id", "t.city", "t.raw_bin"].iter().enumerate() {
                            thrift_write_hdr(&mut body, 11, 1); // columnName
                            thrift_write_str(&mut body, cname.as_bytes());
                            thrift_write_hdr(&mut body, 8, 3); // position
                            body.extend_from_slice(&(pos as i32 + 1).to_be_bytes());
                            body.push(0);
                        }
                        body.push(0); // stop TTableSchema
                        body.push(0); // stop resp
                    }
                    "FetchResults" => {
                        thrift_ok_status(&mut body);
                        thrift_write_hdr(&mut body, 12, 3); // TRowSet
                        thrift_write_hdr(&mut body, 10, 1); // startRowOffset
                        body.extend_from_slice(&(fetched as i64).to_be_bytes());
                        thrift_write_hdr(&mut body, 15, 2); // empty legacy rows
                        body.push(12);
                        body.extend_from_slice(&0u32.to_be_bytes());

                        let take = (total_rows.saturating_sub(fetched)).min(1000);
                        thrift_write_hdr(&mut body, 15, 3); // columns list<TColumn>
                        body.push(12); // T_STRUCT
                        if take == 0 {
                            body.extend_from_slice(&0u32.to_be_bytes());
                        } else {
                            body.extend_from_slice(&3u32.to_be_bytes());
                            // Col 0: i64Val (fid=5)
                            thrift_write_hdr(&mut body, 12, 5);
                            thrift_write_hdr(&mut body, 15, 1);
                            body.push(10); // T_I64
                            body.extend_from_slice(&(take as u32).to_be_bytes());
                            for r in 0..take {
                                body.extend_from_slice(&((fetched + r + 1) as i64).to_be_bytes());
                            }
                            let null_bytes_len = take.div_ceil(8);
                            let zero_nulls = vec![0u8; null_bytes_len];
                            thrift_write_hdr(&mut body, 11, 2);
                            thrift_write_str(&mut body, &zero_nulls);
                            body.push(0); // stop TI64Column
                            body.push(0); // stop TColumn 0

                            // Col 1: stringVal (fid=7) with every 5th row NULL via TColumn.nulls bitmask!
                            thrift_write_hdr(&mut body, 12, 7);
                            thrift_write_hdr(&mut body, 15, 1);
                            body.push(11); // T_STRING
                            body.extend_from_slice(&(take as u32).to_be_bytes());
                            let mut str_nulls = vec![0u8; null_bytes_len];
                            for r in 0..take {
                                let gidx = fetched + r;
                                if gidx.is_multiple_of(5) {
                                    str_nulls[r / 8] |= 1u8 << (r % 8);
                                    thrift_write_str(&mut body, b"");
                                } else {
                                    let val = format!("北京,区\"{}", gidx);
                                    thrift_write_str(&mut body, val.as_bytes());
                                }
                            }
                            thrift_write_hdr(&mut body, 11, 2);
                            thrift_write_str(&mut body, &str_nulls);
                            body.push(0); // stop TStringColumn
                            body.push(0); // stop TColumn 1

                            // Col 2: binaryVal (fid=8)
                            thrift_write_hdr(&mut body, 12, 8);
                            thrift_write_hdr(&mut body, 15, 1);
                            body.push(11); // T_STRING/BINARY
                            body.extend_from_slice(&(take as u32).to_be_bytes());
                            for _ in 0..take {
                                thrift_write_str(&mut body, &[0xDE, 0xAD]);
                            }
                            thrift_write_hdr(&mut body, 11, 2);
                            thrift_write_str(&mut body, &zero_nulls);
                            body.push(0); // stop TBinaryColumn
                            body.push(0); // stop TColumn 2

                            fetched += take;
                        }
                        body.push(0); // stop TRowSet
                        body.push(0); // stop TFetchResultsResp
                    }
                    "CloseOperation" | "CloseSession" => {
                        thrift_ok_status(&mut body);
                        body.push(0);
                    }
                    _ => {
                        thrift_ok_status(&mut body);
                        body.push(0);
                    }
                }
                let resp = thrift_reply_frame(&method, seq, &body);
                if sock.write_all(&resp).is_err() || sock.flush().is_err() {
                    break;
                }
                if method == "CloseSession" {
                    break;
                }
            }
        });
        (port, handle)
    }

    #[test]
    fn test_path_resolution_compound_ext_split_and_rename_policy() {
        let dir = test_dir("paths");
        let p_gz = dir.join("orders.csv.gz");
        let (_, stem, ext) = split_stem_and_compound_ext(&p_gz);
        assert_eq!(stem, "orders");
        assert_eq!(ext, ".csv.gz");

        // Overwrite policy keeps exact stem
        let (p0, s0, e0) = resolve_output_base(&p_gz, 0, OverwritePolicy::Overwrite);
        assert_eq!(format_part_path(&p0, &s0, &e0, 0, 1), p_gz);

        // Create existing orders.csv.gz and orders_1.csv.gz -> rename picks orders_2.csv.gz
        fs::write(&p_gz, b"x").unwrap();
        fs::write(dir.join("orders_1.csv.gz"), b"x").unwrap();
        let (p1, s1, e1) = resolve_output_base(&p_gz, 0, OverwritePolicy::Rename);
        assert_eq!(format_part_path(&p1, &s1, &e1, 0, 1), dir.join("orders_2.csv.gz"));

        // Split naming preserves compound ext + increments stem together
        fs::write(dir.join("orders_part0001.csv.gz"), b"x").unwrap();
        let (p2, s2, e2) = resolve_output_base(&p_gz, 1000, OverwritePolicy::Rename);
        assert_eq!(
            format_part_path(&p2, &s2, &e2, 1000, 1),
            dir.join("orders_1_part0001.csv.gz")
        );
        assert_eq!(
            format_part_path(&p2, &s2, &e2, 1000, 2),
            dir.join("orders_1_part0002.csv.gz")
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_fast_quote_aware_row_counter_and_header_sniff() {
        let mut c = FastQuoteAwareRowCounter::new(b'"', b'"', true);
        let part1 = b"id,\"user,name\",memo\n1,\"Alice\",\"line1\nli";
        let part2 = b"ne2\"\n2,\"Bob \"\"B\"\"\",ok\n";
        let r1 = c.push(part1);
        let r2 = c.push(part2);
        let total = c.finish();
        assert_eq!(r1 + r2, 3);
        assert_eq!(total, 3);
        assert_eq!(
            c.parse_captured_headers(b',', b'"', b'"'),
            vec!["id", "user,name", "memo"]
        );
    }

    #[test]
    fn test_dws_zero_parse_copy_out_and_gzip_real_tcp_mock() {
        let dir = test_dir("dws_zp");
        let n_rows = 20_000usize;
        let mut raw_rows = Vec::with_capacity(n_rows * 48);
        for i in 1..=n_rows {
            raw_rows.extend_from_slice(
                format!("{},\"用户,{}号\",1380000{:04},{:.2}\n", i, i, i % 10000, i as f64 * 1.5)
                    .as_bytes(),
            );
        }

        let captured = Arc::new(Mutex::new(Vec::<String>::new()));
        let (port, srv) = spawn_mock_pg_copy_server(raw_rows.clone(), n_rows as u64, captured.clone(), 2);

        let src = EndpointConfig {
            db_type: "DWS".to_string(),
            host: "127.0.0.1".to_string(),
            port,
            dbname: "dw".to_string(),
            default_schema: "dw".to_string(),
            user: "gauss".to_string(),
            password: "pwd".to_string(),
            sslmode: "disable".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: HashMap::new(),
        };

        // 1) Plain UTF-8 BOM Zero-Parse with custom headers
        let out_plain = dir.join("dws_orders.csv");
        let spec_plain = CsvExportSpec {
            output_path: out_plain.to_string_lossy().to_string(),
            encoding: "utf-8-bom".to_string(),
            headers: vec!["订单ID".into(), "姓名".into(), "手机号".into(), "金额".into()],
            ..CsvExportSpec::default()
        };
        let env1 = base_envelope(src.clone(), spec_plain);
        let done1 = execute_job_envelope(&env1, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done1["ok"], true, "done1={}", done1);
        assert_eq!(done1["route_mode"], "dws_zero_parse_copy_out");
        assert_eq!(done1["rows_written"], n_rows as u64);
        assert_eq!(done1["files_written"], 1);
        let disk1 = fs::read(&out_plain).unwrap();
        assert!(disk1.starts_with(&[0xEF, 0xBB, 0xBF]));
        let text1 = String::from_utf8(disk1[3..].to_vec()).unwrap();
        assert!(text1.starts_with("订单ID,姓名,手机号,金额\n1,\"用户,1号\",13800000001,1.50\n"));
        assert_eq!(done1["exported_files"][0]["sha256"].as_str().unwrap(), sha256_bytes(&disk1));
        assert_eq!(done1["exported_files"][0]["bytes"].as_u64().unwrap(), disk1.len() as u64);

        // 2) Streaming Gzip `.csv.gz` Zero-Parse
        let out_gz = dir.join("dws_orders.csv.gz");
        let spec_gz = CsvExportSpec {
            output_path: out_gz.to_string_lossy().to_string(),
            encoding: "utf-8".to_string(),
            compression: "gzip".to_string(),
            headers: vec!["id".into(), "name".into(), "phone".into(), "amt".into()],
            ..CsvExportSpec::default()
        };
        let env2 = base_envelope(src, spec_gz);
        let done2 = execute_job_envelope(&env2, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done2["ok"], true, "done2={}", done2);
        assert_eq!(done2["route_mode"], "dws_zero_parse_copy_out");
        assert_eq!(done2["rows_written"], n_rows as u64);
        let gz_bytes = fs::read(&out_gz).unwrap();
        assert_eq!(done2["exported_files"][0]["sha256"].as_str().unwrap(), sha256_bytes(&gz_bytes));
        let mut dec = GzDecoder::new(gz_bytes.as_slice());
        let mut plain_from_gz = String::new();
        dec.read_to_string(&mut plain_from_gz).unwrap();
        assert!(plain_from_gz.starts_with("id,name,phone,amt\n1,\"用户,1号\","));
        assert_eq!(plain_from_gz.lines().count(), n_rows + 1);

        let sqls = captured.lock().unwrap().clone();
        assert_eq!(sqls.len(), 2);
        assert!(sqls[0].contains("HEADER false") && sqls[0].contains("ENCODING 'UTF8'"));

        let _ = srv.join();
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_dws_transcode_gb18030_utf16le_masking_split_and_crlf_real_tcp_mock() {
        let dir = test_dir("dws_b");
        let mut pg_rows = Vec::new();
        for i in 1..=16usize {
            let amt = if i.is_multiple_of(4) { "\\N".to_string() } else { format!("{}.50", i * 10) };
            pg_rows.extend_from_slice(
                format!("{},张三,1381234{:04},{}\n", i, i, amt).as_bytes(),
            );
        }

        let captured = Arc::new(Mutex::new(Vec::<String>::new()));
        let (port, srv) = spawn_mock_pg_copy_server(pg_rows, 16, captured, 2);

        let src = EndpointConfig {
            db_type: "DWS".to_string(),
            host: "127.0.0.1".to_string(),
            port,
            dbname: "dw".to_string(),
            default_schema: "dw".to_string(),
            user: "gauss".to_string(),
            password: "pwd".to_string(),
            sslmode: "disable".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: HashMap::new(),
        };

        // 1) GB18030 + phone/name masking + split_rows=7 + CRLF + custom NULL token
        let out_gb = dir.join("masked.csv");
        let spec_gb = CsvExportSpec {
            output_path: out_gb.to_string_lossy().to_string(),
            encoding: "gb18030".to_string(),
            delimiter: "|".to_string(),
            null_token: "NULL".to_string(),
            line_ending: "crlf".to_string(),
            split_rows: 7,
            headers: vec!["编号".into(), "姓名".into(), "手机".into(), "金额".into()],
            ..CsvExportSpec::default()
        };
        let mut env_gb = base_envelope(src.clone(), spec_gb);
        env_gb.column_mappings = vec![
            ColumnMappingSpec { source_column: "id".into(), target_column: "id".into(), source_type: "".into(), target_type: "".into(), keep: true, mask_rule: "none".into() },
            ColumnMappingSpec { source_column: "name".into(), target_column: "name".into(), source_type: "".into(), target_type: "".into(), keep: true, mask_rule: "name".into() },
            ColumnMappingSpec { source_column: "phone".into(), target_column: "phone".into(), source_type: "".into(), target_type: "".into(), keep: true, mask_rule: "phone".into() },
            ColumnMappingSpec { source_column: "amt".into(), target_column: "amt".into(), source_type: "".into(), target_type: "".into(), keep: true, mask_rule: "none".into() },
        ];
        let done_gb = execute_job_envelope(&env_gb, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done_gb["ok"], true, "done_gb={}", done_gb);
        assert_eq!(done_gb["route_mode"], "dws_transcode_copy_out");
        assert_eq!(done_gb["rows_written"], 16);
        assert_eq!(done_gb["files_written"], 3); // 7 + 7 + 2

        let files = done_gb["exported_files"].as_array().unwrap();
        assert_eq!(files.len(), 3);
        assert_eq!(files[0]["file_name"], "masked_part0001.csv");
        assert_eq!(files[0]["rows"], 7);
        assert_eq!(files[1]["file_name"], "masked_part0002.csv");
        assert_eq!(files[1]["rows"], 7);
        assert_eq!(files[2]["file_name"], "masked_part0003.csv");
        assert_eq!(files[2]["rows"], 2);

        for f in files {
            let raw = fs::read(f["file_path"].as_str().unwrap()).unwrap();
            assert_eq!(f["sha256"].as_str().unwrap(), sha256_bytes(&raw));
            let (decoded, _, had_err) = GB18030.decode(&raw);
            assert!(!had_err);
            assert!(decoded.starts_with("编号|姓名|手机|金额\r\n"));
            assert!(decoded.contains("|张*|138****"));
        }
        let raw_p1 = fs::read(files[0]["file_path"].as_str().unwrap()).unwrap();
        let (dec_p1, _, _) = GB18030.decode(&raw_p1);
        assert!(dec_p1.contains("4|张*|138****0004|NULL\r\n"));

        // 2) UTF-16LE with true FF FE BOM
        let out_u16 = dir.join("utf16.csv");
        let spec_u16 = CsvExportSpec {
            output_path: out_u16.to_string_lossy().to_string(),
            encoding: "utf-16le".to_string(),
            headers: vec!["编号".into(), "姓名".into(), "手机".into(), "金额".into()],
            ..CsvExportSpec::default()
        };
        let env_u16 = base_envelope(src, spec_u16);
        let done_u16 = execute_job_envelope(&env_u16, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done_u16["ok"], true, "done_u16={}", done_u16);
        let u16_bytes = fs::read(&out_u16).unwrap();
        assert!(u16_bytes.starts_with(&[0xFF, 0xFE]));
        let code_units: Vec<u16> = u16_bytes[2..]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|&c| u16::from_le_bytes(c))
            .collect();
        let decoded_u16 = String::from_utf16(&code_units).unwrap();
        assert!(decoded_u16.starts_with("编号,姓名,手机,金额\n1,张三,13812340001,10.50\n"));

        let _ = srv.join();
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_inceptor_columnar_csv_export_real_tcp_mock() {
        let dir = test_dir("inceptor");
        let (port, srv) = spawn_mock_inceptor_columnar_server(2500);
        let src = EndpointConfig {
            db_type: "INCEPTOR".to_string(),
            host: "127.0.0.1".to_string(),
            port,
            dbname: "default".to_string(),
            default_schema: "default".to_string(),
            user: "hive".to_string(),
            password: "pwd".to_string(),
            sslmode: "disable".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: HashMap::new(),
        };

        let out_csv = dir.join("inceptor_custom.csv");
        let spec = CsvExportSpec {
            output_path: out_csv.to_string_lossy().to_string(),
            source_sql: "SELECT id, city, raw_bin FROM default.t".to_string(),
            encoding: "utf-8-bom".to_string(),
            null_token: "N/A".to_string(),
            headers: Vec::new(), // auto-discover via GetResultSetMetadata!
            ..CsvExportSpec::default()
        };
        let mut env = base_envelope(src, spec);
        env.target_cols.clear(); // force metadata discovery
        let done = execute_job_envelope(&env, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done["ok"], true, "done={}", done);
        assert_eq!(done["route_mode"], "inceptor_columnar_csv_export");
        assert_eq!(done["rows_written"], 2500);
        assert_eq!(done["headers"], json!(["id", "city", "raw_bin"]));

        let disk = fs::read(&out_csv).unwrap();
        assert!(disk.starts_with(&[0xEF, 0xBB, 0xBF]));
        let text = String::from_utf8(disk[3..].to_vec()).unwrap();
        let mut lines = text.lines();
        assert_eq!(lines.next().unwrap(), "id,city,raw_bin");
        // Row 0 had city=NULL via TColumn.nulls bitmask!
        assert_eq!(lines.next().unwrap(), "1,N/A,\\xdead");
        // Row 1 has embedded comma & quote properly escaped!
        assert_eq!(lines.next().unwrap(), "2,\"北京,区\"\"1\",\\xdead");
        assert_eq!(text.lines().count(), 2501);

        let _ = srv.join();
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_sqlite_custom_sql_order_limit_zero_rows_and_atomic_tmp_cleanup() {
        let dir = test_dir("sqlite");
        let db_path = dir.join("src.db");
        {
            let conn = rusqlite::Connection::open(&db_path).unwrap();
            conn.execute_batch(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT, price REAL);
                 INSERT INTO items VALUES (1, '苹果', 3.5), (2, '香蕉,特价', NULL), (3, '橙子', 5.0), (4, '葡萄', 8.0), (5, '西瓜', 12.0);",
            )
            .unwrap();
        }
        let src = EndpointConfig {
            db_type: "SQLITE".to_string(),
            host: String::new(),
            port: 0,
            dbname: db_path.to_string_lossy().to_string(),
            default_schema: "main".to_string(),
            user: String::new(),
            password: String::new(),
            sslmode: "disable".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: db_path.to_string_lossy().to_string(),
            extra_props: HashMap::new(),
        };

        // 1) Custom SQL with ORDER BY + row_limit = 3 + auto-discovered headers
        let out_lim = dir.join("items_top3.csv");
        let spec_lim = CsvExportSpec {
            output_path: out_lim.to_string_lossy().to_string(),
            source_sql: "SELECT id, title, price FROM items ORDER BY id DESC".to_string(),
            encoding: "utf-8".to_string(),
            row_limit: 3,
            ..CsvExportSpec::default()
        };
        let mut env_lim = base_envelope(src.clone(), spec_lim);
        env_lim.target_cols.clear();
        let done_lim = execute_job_envelope(&env_lim, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done_lim["ok"], true, "done_lim={}", done_lim);
        assert_eq!(done_lim["route_mode"], "sqlite_streaming_csv_export");
        assert_eq!(done_lim["rows_written"], 3);
        let txt_lim = fs::read_to_string(&out_lim).unwrap();
        assert_eq!(txt_lim, "id,title,price\n5,西瓜,12\n4,葡萄,8\n3,橙子,5\n");

        // 2) Zero-row export must still commit 1 valid file with BOM + header (`rows: 0`)
        let out_zero = dir.join("items_empty.csv");
        let spec_zero = CsvExportSpec {
            output_path: out_zero.to_string_lossy().to_string(),
            source_sql: "SELECT id, title FROM items WHERE id < 0".to_string(),
            encoding: "utf-8-bom".to_string(),
            ..CsvExportSpec::default()
        };
        let mut env_zero = base_envelope(src.clone(), spec_zero);
        env_zero.target_cols.clear();
        let done_zero = execute_job_envelope(&env_zero, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done_zero["ok"], true, "done_zero={}", done_zero);
        assert_eq!(done_zero["rows_written"], 0);
        assert_eq!(done_zero["files_written"], 1);
        let raw_zero = fs::read(&out_zero).unwrap();
        assert_eq!(raw_zero, b"\xEF\xBB\xBFid,title\n");
        assert_eq!(done_zero["exported_files"][0]["bytes"], raw_zero.len() as u64);
        assert_eq!(done_zero["exported_files"][0]["sha256"], sha256_bytes(&raw_zero));

        // 3) Atomic `.tmp.<pid>` cleanup on drop / pre-aborted cancel
        let out_abort = dir.join("aborted.csv");
        {
            let mut w = AtomicCsvFileWriter::create(
                out_abort.clone(),
                1,
                ExportCompression::None,
                ExportEncoding::Utf8,
            )
            .unwrap();
            let tmp_p = w.tmp_path().to_path_buf();
            w.write_raw(b"partial data").unwrap();
            assert!(tmp_p.exists());
            drop(w);
            assert!(!tmp_p.exists(), ".tmp.<pid> must be cleaned up on drop");
            assert!(!out_abort.exists(), "final target must not exist on uncommitted drop");
        }

        let cancel = CancelCoordinator::new();
        cancel.request_abort();
        let spec_ab = CsvExportSpec {
            output_path: out_abort.to_string_lossy().to_string(),
            source_sql: "SELECT id, title FROM items".to_string(),
            ..CsvExportSpec::default()
        };
        let env_ab = base_envelope(src, spec_ab);
        let done_ab = execute_job_envelope(&env_ab, &Emitter::new(true), &cancel);
        assert_eq!(done_ab["ok"], false);
        assert!(!out_abort.exists());
        let left_tmps: Vec<_> = fs::read_dir(&dir)
            .unwrap()
            .flatten()
            .filter(|e| e.file_name().to_string_lossy().contains(".tmp."))
            .collect();
        assert!(left_tmps.is_empty(), "zero .tmp files may remain after cancel");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_dws_zero_parse_pg_header_autodiscovery_and_multishard() {
        let dir = test_dir("dws_hdr_multi");
        // 1) Auto-discover header via PG `HEADER true` when `headers` & `target_cols` are empty
        let payload_with_hdr = b"col_a,col_b\n10,alpha\n20,beta\n".to_vec();
        let cap1 = Arc::new(Mutex::new(Vec::<String>::new()));
        let (port1, srv1) = spawn_mock_pg_copy_server(payload_with_hdr, 2, cap1.clone(), 1);
        let src1 = EndpointConfig {
            db_type: "DWS".to_string(),
            host: "127.0.0.1".to_string(),
            port: port1,
            dbname: "dw".to_string(),
            default_schema: "dw".to_string(),
            user: "u".to_string(),
            password: "p".to_string(),
            sslmode: "disable".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: HashMap::new(),
        };
        let out1 = dir.join("autodisc.csv");
        let spec1 = CsvExportSpec {
            output_path: out1.to_string_lossy().to_string(),
            source_sql: "SELECT col_a, col_b FROM dw.t".to_string(),
            encoding: "utf-8".to_string(),
            headers: Vec::new(),
            ..CsvExportSpec::default()
        };
        let mut env1 = base_envelope(src1, spec1);
        env1.target_cols.clear();
        let done1 = execute_job_envelope(&env1, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done1["ok"], true, "done1={}", done1);
        assert_eq!(done1["route_mode"], "dws_zero_parse_copy_out");
        assert_eq!(done1["rows_written"], 2);
        assert_eq!(done1["headers"], json!(["col_a", "col_b"]));
        assert_eq!(fs::read_to_string(&out1).unwrap(), "col_a,col_b\n10,alpha\n20,beta\n");
        assert!(cap1.lock().unwrap()[0].contains("HEADER true"));
        let _ = srv1.join();

        // 2) Multi-shard parallel Zero-Parse DWS COPY TO STDOUT (3 shards into single atomic CSV)
        let shard_payload = b"1,row_a\n2,row_b\n".to_vec();
        let cap2 = Arc::new(Mutex::new(Vec::<String>::new()));
        let (port2, srv2) = spawn_mock_pg_copy_server(shard_payload, 2, cap2.clone(), 3);
        let src2 = EndpointConfig {
            db_type: "DWS".to_string(),
            host: "127.0.0.1".to_string(),
            port: port2,
            dbname: "dw".to_string(),
            default_schema: "dw".to_string(),
            user: "u".to_string(),
            password: "p".to_string(),
            sslmode: "disable".to_string(),
            auth_mode: "LDAP".to_string(),
            sqlite_path: String::new(),
            extra_props: HashMap::new(),
        };
        let out2 = dir.join("multishard.csv");
        let spec2 = CsvExportSpec {
            output_path: out2.to_string_lossy().to_string(),
            encoding: "utf-8".to_string(),
            headers: vec!["id".into(), "val".into()],
            ..CsvExportSpec::default()
        };
        let mut env2 = base_envelope(src2, spec2);
        env2.select_exprs = vec!["\"id\"".into(), "\"val\"".into()];
        env2.target_cols = vec!["id".into(), "val".into()];
        env2.shards = (0..3)
            .map(|i| ShardSpec {
                shard_id: format!("s{}", i),
                shard_idx: i,
                label: format!("分区 {}", i),
                predicate_sql: format!("p = {}", i),
                partition_name: String::new(),
                partition_names: Vec::new(),
                table_sample_sql: String::new(),
                status: "pending".to_string(),
                strategy: "partition".to_string(),
                archive_shard: None,
            })
            .collect();
        let done2 = execute_job_envelope(&env2, &Emitter::new(true), &CancelCoordinator::new());
        assert_eq!(done2["ok"], true, "done2={}", done2);
        assert_eq!(done2["route_mode"], "dws_zero_parse_copy_out");
        assert_eq!(done2["rows_written"], 6);
        assert_eq!(done2["done_shards"], 3);
        let content2 = fs::read_to_string(&out2).unwrap();
        assert!(content2.starts_with("id,val\n"));
        assert_eq!(content2.lines().count(), 7); // 1 header + 6 rows
        let _ = srv2.join();
        let _ = fs::remove_dir_all(&dir);
    }
}
