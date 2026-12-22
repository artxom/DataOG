//! High-speed streaming CSV import engine for Huawei DWS / PostgreSQL and Transwarp Inceptor.
//!
//! Two execution fast-paths:
//! 1. **Zero-Parse Direct Parallel COPY (DWS / PGSQL / KingbaseES)**:
//!    When UTF-8 CSV columns map 1:1 with no reordering/masking/constants/trimming, uses SIMD `memchr`
//!    quote-aware newline chunking directly on raw bytes (stripping BOM, header, blank lines, and stray NULs)
//!    feeding 8-16 parallel persistent `COPY FROM STDIN` writers (64-128 MB CU commit windows).
//! 2. **Multi-Core Parallel Chunk Parser + SIMD Transcoder + Projector + Masker**:
//!    Splits raw CSV into quote-aware multi-MB chunks and dispatches across `min(8, cpu_cores)` worker threads
//!    for parallel GB18030/GBK/Latin1/UTF-8 decoding (`encoding_rs`), RFC-4180 parsing, column subset/reordering,
//!    constant/partition-key injection, inline masking, and zero-alloc PG-CSV (`NULL '\N'`) encoding straight into
//!    DWS parallel `COPY` or Inceptor 16-session Hyper-Vectorized `LATERAL VIEW explode` writers!

use crate::masking::{write_pg_csv_row, RowMasker};
use crate::pg_wire::CopyInOptions;
use crate::protocol::{CancelCoordinator, CsvSourceSpec};
use crossbeam_channel::bounded;
use encoding_rs::{Decoder, Encoding, GB18030, UTF_16BE, UTF_16LE, UTF_8, WINDOWS_1252};
use flate2::read::MultiGzDecoder;
use std::borrow::Cow;
use std::fs::File;
use std::io::{self, BufReader, Read};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;

const IO_BUF_BYTES: usize = 2 * 1024 * 1024;
const RAW_READ_BUF_BYTES: usize = 512 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SourceEncodingKind {
    Utf8,
    Gb18030,
    Latin1,
    Utf16Le,
    Utf16Be,
}

fn classify_encoding(raw: &str) -> SourceEncodingKind {
    let low = raw.trim().to_lowercase().replace('_', "-");
    match low.as_str() {
        "" | "auto" | "utf-8" | "utf8" | "utf-8-sig" | "utf8-sig" | "ascii" => SourceEncodingKind::Utf8,
        "gb18030" | "gbk" | "gb2312" | "cp936" => SourceEncodingKind::Gb18030,
        "utf-16" | "utf16" | "utf-16le" | "utf-16-le" | "utf16le" => SourceEncodingKind::Utf16Le,
        "utf-16be" | "utf-16-be" | "utf16be" => SourceEncodingKind::Utf16Be,
        "latin1" | "latin-1" | "iso-8859-1" | "cp1252" | "windows-1252" => SourceEncodingKind::Latin1,
        _ => SourceEncodingKind::Utf8,
    }
}

fn single_ascii_byte(s: &str, default: u8) -> u8 {
    let bytes = s.as_bytes();
    if bytes.len() == 1 && bytes[0] < 128 {
        bytes[0]
    } else if s == "\\t" {
        b'\t'
    } else if s == "\\x01" {
        b'\x01'
    } else {
        default
    }
}

fn optional_ascii_byte(s: &str) -> u8 {
    if s.is_empty() {
        return 0;
    }
    let bytes = s.as_bytes();
    if bytes.len() == 1 && bytes[0] < 128 {
        bytes[0]
    } else {
        0
    }
}

/// Evaluate whether a CSV import job qualifies for Huawei DWS / PostgreSQL zero-parse raw COPY passthrough.
pub fn resolve_zero_parse_copy_opts(
    spec: &CsvSourceSpec,
    is_pg_dws_target: bool,
    has_masker: bool,
) -> Option<CopyInOptions> {
    if !is_pg_dws_target || has_masker || !spec.zero_parse_eligible {
        return None;
    }
    if classify_encoding(&spec.encoding) != SourceEncodingKind::Utf8 {
        return None;
    }
    if spec.trim_whitespace {
        return None;
    }
    let delim = single_ascii_byte(&spec.delimiter, b',');
    let quote = optional_ascii_byte(&spec.quote_char);
    let esc = optional_ascii_byte(&spec.escape_char);
    if delim == 0 || matches!(delim, b'\r' | b'\n' | b'\'' | b'\\') {
        return None;
    }
    if quote == 0 || quote == delim || matches!(quote, b'\r' | b'\n' | b'\'' | b'\\') {
        return None;
    }
    if esc != 0 && esc != quote {
        return None;
    }
    if spec.source_col_count == 0 || spec.projections.len() != spec.source_col_count {
        return None;
    }
    for (idx, p) in spec.projections.iter().enumerate() {
        if p.csv_index != Some(idx) || p.constant_value.is_some() || p.constant_is_null {
            return None;
        }
    }
    let non_empty_nulls: Vec<&str> = spec
        .null_values
        .iter()
        .map(|s| s.as_str())
        .filter(|s| !s.is_empty())
        .collect();
    let null_str = if spec.empty_as_null {
        if !non_empty_nulls.is_empty() {
            return None;
        }
        String::new()
    } else {
        if non_empty_nulls.len() != 1 {
            return None;
        }
        let nv = non_empty_nulls[0];
        if nv.len() > 16 || nv.contains('\'') || nv.contains('\n') || nv.contains('\r') {
            return None;
        }
        nv.to_string()
    };
    Some(CopyInOptions {
        delimiter: delim,
        quote,
        null_str,
    })
}

/// Streaming decoder wrapper used only for non-ASCII-superset encodings (UTF-16LE/BE)
/// or GB18030 files with custom escape/quote bytes >= 0x30 that could collide with trail bytes.
struct StreamingUtf8Transcoder<R: Read> {
    inner: R,
    decoder: Decoder,
    in_buf: Vec<u8>,
    in_pos: usize,
    in_len: usize,
    out_buf: Vec<u8>,
    out_pos: usize,
    out_len: usize,
    eof: bool,
    bom_checked: bool,
    auto_utf16_bom: bool,
}

impl<R: Read> StreamingUtf8Transcoder<R> {
    fn new(inner: R, enc: &'static Encoding, auto_utf16_bom: bool) -> Self {
        Self {
            inner,
            decoder: enc.new_decoder_with_bom_removal(),
            in_buf: vec![0u8; 256 * 1024],
            in_pos: 0,
            in_len: 0,
            out_buf: vec![0u8; 512 * 1024],
            out_pos: 0,
            out_len: 0,
            eof: false,
            bom_checked: false,
            auto_utf16_bom,
        }
    }

    fn fill_out(&mut self) -> io::Result<()> {
        self.out_pos = 0;
        self.out_len = 0;
        loop {
            if self.in_pos >= self.in_len && !self.eof {
                self.in_pos = 0;
                self.in_len = 0;
                let n = self.inner.read(&mut self.in_buf)?;
                if n == 0 {
                    self.eof = true;
                } else {
                    self.in_len = n;
                    if !self.bom_checked {
                        self.bom_checked = true;
                        if self.auto_utf16_bom && self.in_len >= 2 {
                            if self.in_buf[0] == 0xFE && self.in_buf[1] == 0xFF {
                                self.decoder = UTF_16BE.new_decoder_with_bom_removal();
                            } else if self.in_buf[0] == 0xFF && self.in_buf[1] == 0xFE {
                                self.decoder = UTF_16LE.new_decoder_with_bom_removal();
                            }
                        }
                    }
                }
            }
            let src = &self.in_buf[self.in_pos..self.in_len];
            let (res, read, written, _) =
                self.decoder
                    .decode_to_utf8(src, &mut self.out_buf[self.out_len..], self.eof);
            self.in_pos += read;
            self.out_len += written;
            if self.out_len > 0 || self.eof {
                return Ok(());
            }
            if matches!(res, encoding_rs::CoderResult::OutputFull) {
                return Ok(());
            }
        }
    }
}

impl<R: Read> Read for StreamingUtf8Transcoder<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.out_pos >= self.out_len {
            self.fill_out()?;
            if self.out_len == 0 {
                return Ok(0);
            }
        }
        let avail = self.out_len - self.out_pos;
        let n = avail.min(buf.len());
        buf[..n].copy_from_slice(&self.out_buf[self.out_pos..self.out_pos + n]);
        self.out_pos += n;
        Ok(n)
    }
}

fn open_decompressed_csv_reader(file_path: &str, compression: &str) -> Result<Box<dyn Read + Send>, String> {
    let f = File::open(file_path).map_err(|e| format!("无法打开 CSV 文件: {}", e))?;
    let buffered = BufReader::with_capacity(IO_BUF_BYTES, f);
    let comp = compression.trim().to_lowercase();
    let lower_path = file_path.to_lowercase();
    let eff_comp = if comp == "auto" || comp.is_empty() {
        if lower_path.ends_with(".gz") || lower_path.ends_with(".gzip") {
            "gzip"
        } else if lower_path.ends_with(".zst") || lower_path.ends_with(".zstd") {
            "zstd"
        } else {
            "none"
        }
    } else {
        comp.as_str()
    };
    match eff_comp {
        "gzip" | "gz" => Ok(Box::new(MultiGzDecoder::new(buffered))),
        "zstd" | "zst" => {
            let dec = zstd::stream::read::Decoder::new(buffered)
                .map_err(|e| format!("初始化 Zstd 解压流失败: {}", e))?;
            Ok(Box::new(dec))
        }
        _ => Ok(Box::new(buffered)),
    }
}

/// SIMD `memchr`-accelerated quote-aware raw byte splitter.
/// Never splits inside a quoted field (including embedded `\n` / `\r\n` and `""` / custom escape).
/// Optionally strips standalone blank lines and stray NUL (`0x00`) bytes for Zero-Parse PG/DWS COPY.
struct QuoteAwareCsvSplitter {
    buf: Vec<u8>,
    target_bytes: usize,
    warmup_bytes: usize,
    warmup_remaining: usize,
    quote_byte: u8,
    escape_byte: u8,
    strip_blank_and_nul: bool,
    in_quote: bool,
    escaped: bool,
    cur_rows: u64,
    line_start_pos: usize,
    line_has_content: bool,
}

impl QuoteAwareCsvSplitter {
    fn new(
        target_bytes: usize,
        warmup_bytes: usize,
        warmup_chunks: usize,
        quote_byte: u8,
        escape_byte: u8,
        strip_blank_and_nul: bool,
    ) -> Self {
        let cap = target_bytes.max(64 * 1024) + 65536;
        Self {
            buf: Vec::with_capacity(cap),
            target_bytes: target_bytes.max(4096),
            warmup_bytes: warmup_bytes.max(4096),
            warmup_remaining: warmup_chunks,
            quote_byte,
            escape_byte,
            strip_blank_and_nul,
            in_quote: false,
            escaped: false,
            cur_rows: 0,
            line_start_pos: 0,
            line_has_content: false,
        }
    }

    #[inline]
    fn current_threshold(&self) -> usize {
        if self.warmup_remaining > 0 {
            self.warmup_bytes
        } else {
            self.target_bytes
        }
    }

    #[inline]
    fn append_clean(&mut self, slice: &[u8]) {
        if slice.is_empty() {
            return;
        }
        if !self.line_has_content && slice.iter().any(|&b| b != b'\r' && b != b'\n') {
            self.line_has_content = true;
        }
        if self.strip_blank_and_nul && memchr::memchr(0, slice).is_some() {
            for &b in slice {
                if b != 0 {
                    self.buf.push(b);
                }
            }
        } else {
            self.buf.extend_from_slice(slice);
        }
    }

    fn emit_chunk<F>(&mut self, on_chunk: &mut F) -> Result<(), String>
    where
        F: FnMut(Vec<u8>, u64) -> Result<(), String>,
    {
        if self.buf.is_empty() {
            return Ok(());
        }
        if self.warmup_remaining > 0 {
            self.warmup_remaining -= 1;
        }
        let next_cap = self.current_threshold() + 65536;
        let out = std::mem::replace(&mut self.buf, Vec::with_capacity(next_cap));
        let rows = self.cur_rows;
        self.cur_rows = 0;
        self.line_start_pos = 0;
        self.line_has_content = false;
        on_chunk(out, rows)
    }

    fn push<F>(&mut self, data: &[u8], on_chunk: &mut F) -> Result<(), String>
    where
        F: FnMut(Vec<u8>, u64) -> Result<(), String>,
    {
        let mut pos = 0usize;
        let n = data.len();
        let q = self.quote_byte;
        let esc = self.escape_byte;
        let has_custom_esc = esc != 0 && esc != q;

        while pos < n {
            if !self.in_quote {
                let next_rel = if q != 0 {
                    memchr::memchr2(q, b'\n', &data[pos..])
                } else {
                    memchr::memchr(b'\n', &data[pos..])
                };
                match next_rel {
                    None => {
                        self.append_clean(&data[pos..]);
                        break;
                    }
                    Some(rel) => {
                        let idx = pos + rel;
                        let b = data[idx];
                        if b == b'\n' {
                            self.append_clean(&data[pos..idx]);
                            if self.line_has_content {
                                self.buf.push(b'\n');
                                self.cur_rows += 1;
                                self.line_start_pos = self.buf.len();
                                self.line_has_content = false;
                                if self.buf.len() >= self.current_threshold() {
                                    self.emit_chunk(on_chunk)?;
                                }
                            } else if self.strip_blank_and_nul {
                                // Drop standalone blank line so PG COPY does not fail with missing column data
                                self.buf.truncate(self.line_start_pos);
                            } else {
                                self.buf.push(b'\n');
                                self.line_start_pos = self.buf.len();
                            }
                            pos = idx + 1;
                        } else {
                            // Hit quote_byte outside quote -> enter quoted mode
                            self.append_clean(&data[pos..=idx]);
                            self.in_quote = true;
                            pos = idx + 1;
                        }
                    }
                }
            } else if self.escaped {
                self.append_clean(&data[pos..=pos]);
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
                        self.append_clean(&data[pos..]);
                        break;
                    }
                    Some(rel) => {
                        let idx = pos + rel;
                        let b = data[idx];
                        self.append_clean(&data[pos..=idx]);
                        if has_custom_esc && b == esc {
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
                self.cur_rows += 1;
            } else if self.strip_blank_and_nul {
                self.buf.truncate(self.line_start_pos);
            }
            if !self.buf.is_empty() && self.cur_rows > 0 {
                self.emit_chunk(on_chunk)?;
            }
        }
        Ok(())
    }
}

/// Skip optional UTF-8 BOM and `records_to_skip` complete quote-aware CSV records,
/// returning leftover bytes from the final read buffer that belong to data record #1.
fn skip_bom_and_leading_records(
    reader: &mut dyn Read,
    strip_utf8_bom: bool,
    records_to_skip: usize,
    quote_byte: u8,
    escape_byte: u8,
    cancel: &CancelCoordinator,
) -> Result<Vec<u8>, String> {
    let mut tmp = vec![0u8; 64 * 1024];
    let mut bom_done = !strip_utf8_bom;
    let mut bom_acc: Vec<u8> = Vec::with_capacity(4);
    let mut remaining_skips = records_to_skip;
    let mut in_quote = false;
    let mut escaped = false;
    let has_custom_esc = escape_byte != 0 && escape_byte != quote_byte;

    if bom_done && remaining_skips == 0 {
        return Ok(Vec::new());
    }

    loop {
        if cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        let n = reader
            .read(&mut tmp)
            .map_err(|e| format!("读取 CSV 文件头部失败: {}", e))?;
        if n == 0 {
            if !bom_done {
                let mut rest = bom_acc;
                if rest.starts_with(&[0xEF, 0xBB, 0xBF]) {
                    rest.drain(0..3);
                }
                return Ok(if remaining_skips == 0 { rest } else { Vec::new() });
            }
            return Ok(Vec::new());
        }

        let slice_owned: Vec<u8>;
        let chunk: &[u8] = if !bom_done {
            bom_acc.extend_from_slice(&tmp[..n]);
            if bom_acc.len() < 3 {
                continue;
            }
            bom_done = true;
            if bom_acc.starts_with(&[0xEF, 0xBB, 0xBF]) {
                bom_acc.drain(0..3);
            }
            slice_owned = std::mem::take(&mut bom_acc);
            &slice_owned
        } else {
            &tmp[..n]
        };

        if remaining_skips == 0 {
            return Ok(chunk.to_vec());
        }

        let mut pos = 0usize;
        while pos < chunk.len() && remaining_skips > 0 {
            if !in_quote {
                let next_rel = if quote_byte != 0 {
                    memchr::memchr2(quote_byte, b'\n', &chunk[pos..])
                } else {
                    memchr::memchr(b'\n', &chunk[pos..])
                };
                match next_rel {
                    None => {
                        pos = chunk.len();
                    }
                    Some(rel) => {
                        let idx = pos + rel;
                        if chunk[idx] == b'\n' {
                            remaining_skips -= 1;
                            pos = idx + 1;
                        } else {
                            in_quote = true;
                            pos = idx + 1;
                        }
                    }
                }
            } else if escaped {
                escaped = false;
                pos += 1;
            } else {
                let next_rel = if has_custom_esc {
                    memchr::memchr2(escape_byte, quote_byte, &chunk[pos..])
                } else {
                    memchr::memchr(quote_byte, &chunk[pos..])
                };
                match next_rel {
                    None => {
                        pos = chunk.len();
                    }
                    Some(rel) => {
                        let idx = pos + rel;
                        if has_custom_esc && chunk[idx] == escape_byte {
                            escaped = true;
                        } else {
                            in_quote = false;
                        }
                        pos = idx + 1;
                    }
                }
            }
        }

        if remaining_skips == 0 {
            return Ok(chunk[pos..].to_vec());
        }
    }
}

/// Write a single optional UTF-8 cell in PostgreSQL `COPY (FORMAT csv, NULL '\N')` format
/// directly into `out` with zero heap allocations.
#[inline]
fn write_pg_csv_cell_str(out: &mut Vec<u8>, cell: Option<&str>) {
    match cell {
        None => out.extend_from_slice(b"\\N"),
        Some(s) => {
            let bytes = s.as_bytes();
            let needs_quote = bytes == b"\\N"
                || bytes
                    .iter()
                    .any(|&b| b == b',' || b == b'"' || b == b'\n' || b == b'\r');
            if !needs_quote {
                out.extend_from_slice(bytes);
            } else {
                out.push(b'"');
                for &b in bytes {
                    if b == b'"' {
                        out.push(b'"');
                        out.push(b'"');
                    } else {
                        out.push(b);
                    }
                }
                out.push(b'"');
            }
        }
    }
}

/// Parse, decode, project, normalize NULLs, optionally mask, and encode a raw CSV chunk
/// into a normalized PG-CSV (`NULL '\N'`) byte chunk with zero per-cell heap allocations on the fast path.
fn parse_and_project_csv_chunk(
    raw_bytes: &[u8],
    enc_kind: SourceEncodingKind,
    spec: &CsvSourceSpec,
    delimiter_byte: u8,
    quote_byte: u8,
    escape_byte: u8,
    masker: Option<&RowMasker>,
) -> Result<(Vec<u8>, u64), String> {
    if raw_bytes.is_empty() {
        return Ok((Vec::new(), 0));
    }
    let decoded: Cow<'_, str> = match enc_kind {
        SourceEncodingKind::Utf8 | SourceEncodingKind::Utf16Le | SourceEncodingKind::Utf16Be => {
            match std::str::from_utf8(raw_bytes) {
                Ok(s) => Cow::Borrowed(s),
                Err(_) => String::from_utf8_lossy(raw_bytes),
            }
        }
        SourceEncodingKind::Gb18030 => {
            let (cow, _) = GB18030.decode_without_bom_handling(raw_bytes);
            cow
        }
        SourceEncodingKind::Latin1 => {
            let (cow, _) = WINDOWS_1252.decode_without_bom_handling(raw_bytes);
            cow
        }
    };

    let has_custom_esc = escape_byte != 0 && escape_byte != quote_byte;
    let mut rdr = csv::ReaderBuilder::new()
        .has_headers(false)
        .delimiter(delimiter_byte)
        .flexible(true)
        .quoting(quote_byte != 0)
        .quote(if quote_byte != 0 { quote_byte } else { b'"' })
        .double_quote(!has_custom_esc)
        .escape(if has_custom_esc { Some(escape_byte) } else { None })
        .from_reader(decoded.as_bytes());

    let mut record = csv::StringRecord::new();
    let mut out = Vec::with_capacity(decoded.len() + 4096);
    let mut row_count = 0u64;
    let proj_len = spec.projections.len();
    let empty_as_null = spec.empty_as_null;
    let trim_ws = spec.trim_whitespace;
    let null_vals = &spec.null_values;
    let src_col_cnt = spec.source_col_count;

    let mut mask_cells: Vec<Option<String>> = if masker.is_some() {
        Vec::with_capacity(proj_len)
    } else {
        Vec::new()
    };
    let mut nul_scratch = String::new();

    loop {
        match rdr.read_record(&mut record) {
            Ok(false) => break,
            Ok(true) => {
                if record.is_empty() {
                    continue;
                }
                if record.len() == 1 && record.get(0).unwrap_or("").is_empty() && src_col_cnt > 1 {
                    continue;
                }
                if let Some(m) = masker {
                    mask_cells.clear();
                    for p in &spec.projections {
                        if p.constant_is_null {
                            mask_cells.push(None);
                        } else if let Some(ref cv) = p.constant_value {
                            mask_cells.push(Some(cv.clone()));
                        } else if let Some(ci) = p.csv_index {
                            match record.get(ci) {
                                None => mask_cells.push(None),
                                Some(raw_v) => {
                                    let s_clean: Cow<'_, str> = if raw_v.as_bytes().contains(&0) {
                                        Cow::Owned(raw_v.replace('\0', ""))
                                    } else {
                                        Cow::Borrowed(raw_v)
                                    };
                                    let s = if trim_ws { s_clean.trim() } else { s_clean.as_ref() };
                                    if (empty_as_null && s.is_empty())
                                        || null_vals.iter().any(|nv| nv == s)
                                    {
                                        mask_cells.push(None);
                                    } else {
                                        mask_cells.push(Some(s.to_string()));
                                    }
                                }
                            }
                        } else {
                            mask_cells.push(None);
                        }
                    }
                    m.apply_to_row(&mut mask_cells);
                    write_pg_csv_row(&mut out, &mask_cells);
                } else {
                    for (out_i, p) in spec.projections.iter().enumerate() {
                        if out_i > 0 {
                            out.push(b',');
                        }
                        if p.constant_is_null {
                            write_pg_csv_cell_str(&mut out, None);
                        } else if let Some(ref cv) = p.constant_value {
                            write_pg_csv_cell_str(&mut out, Some(cv.as_str()));
                        } else if let Some(ci) = p.csv_index {
                            match record.get(ci) {
                                None => write_pg_csv_cell_str(&mut out, None),
                                Some(raw_v) => {
                                    let s: &str = if raw_v.as_bytes().contains(&0) {
                                        nul_scratch.clear();
                                        for ch in raw_v.chars() {
                                            if ch != '\0' {
                                                nul_scratch.push(ch);
                                            }
                                        }
                                        if trim_ws {
                                            nul_scratch.trim()
                                        } else {
                                            nul_scratch.as_str()
                                        }
                                    } else if trim_ws {
                                        raw_v.trim()
                                    } else {
                                        raw_v
                                    };
                                    if (empty_as_null && s.is_empty())
                                        || null_vals.iter().any(|nv| nv == s)
                                    {
                                        write_pg_csv_cell_str(&mut out, None);
                                    } else {
                                        write_pg_csv_cell_str(&mut out, Some(s));
                                    }
                                }
                            }
                        } else {
                            write_pg_csv_cell_str(&mut out, None);
                        }
                    }
                    out.push(b'\n');
                }
                row_count += 1;
            }
            Err(e) => {
                return Err(format!("解析 CSV 记录失败: {}", e));
            }
        }
    }

    Ok((out, row_count))
}

/// Path 1: Zero-Parse Direct Parallel COPY streamer for eligible UTF-8 DWS/PG CSVs.
/// Streams raw byte chunks directly on unquoted `\n` boundaries without parsing any columns.
#[allow(clippy::too_many_arguments)]
pub fn stream_csv_zero_parse<F>(
    spec: &CsvSourceSpec,
    chunk_bytes: usize,
    fanout_writers: usize,
    enable_warmup: bool,
    cancel: &CancelCoordinator,
    shard_cancel: &CancelCoordinator,
    mut on_chunk: F,
) -> Result<(), String>
where
    F: FnMut(Vec<u8>, u64) -> Result<(), String>,
{
    let mut reader = open_decompressed_csv_reader(&spec.file_path, &spec.compression)?;
    let quote_byte = optional_ascii_byte(&spec.quote_char);
    let escape_byte = optional_ascii_byte(&spec.escape_char);
    let records_to_skip = spec.skip_rows + if spec.has_header { 1 } else { 0 };

    let leftover = skip_bom_and_leading_records(
        reader.as_mut(),
        true,
        records_to_skip,
        quote_byte,
        escape_byte,
        cancel,
    )?;

    let (warmup_bytes, warmup_chunks) = if enable_warmup && fanout_writers > 1 {
        let wb = (chunk_bytes / 8).clamp(256 * 1024, 1024 * 1024);
        (wb, fanout_writers.saturating_mul(2).clamp(2, 32))
    } else {
        (chunk_bytes, 0)
    };

    let mut splitter = QuoteAwareCsvSplitter::new(
        chunk_bytes,
        warmup_bytes,
        warmup_chunks,
        quote_byte,
        escape_byte,
        true,
    );

    if !leftover.is_empty() {
        splitter.push(&leftover, &mut on_chunk)?;
    }

    let mut io_buf = vec![0u8; RAW_READ_BUF_BYTES];
    loop {
        if cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        if shard_cancel.is_aborted() {
            return Err("目标写入通道发生异常，已中止 CSV 读取".to_string());
        }
        let n = reader
            .read(&mut io_buf)
            .map_err(|e| format!("读取 CSV 文件失败: {}", e))?;
        if n == 0 {
            break;
        }
        splitter.push(&io_buf[..n], &mut on_chunk)?;
    }
    splitter.finish(&mut on_chunk)
}

/// Path 2: Multi-Core Parallel CSV Parser + SIMD Transcoder + Column Projector + Inline Masker.
/// Emits normalized PostgreSQL COPY CSV (`NULL '\N'`) chunks via `on_chunk` ready for DWS COPY,
/// Inceptor Hyper-Vectorized `LATERAL VIEW explode`, Doris Stream Load, MySQL, or SQLite writers.
#[allow(clippy::too_many_arguments)]
pub fn stream_csv_multicore_to_pg_csv<F>(
    spec: &CsvSourceSpec,
    masker: Option<RowMasker>,
    chunk_bytes: usize,
    fanout_writers: usize,
    enable_warmup: bool,
    cancel: &CancelCoordinator,
    shard_cancel: &CancelCoordinator,
    mut on_chunk: F,
) -> Result<(), String>
where
    F: FnMut(Vec<u8>, u64) -> Result<(), String>,
{
    let raw_reader = open_decompressed_csv_reader(&spec.file_path, &spec.compression)?;
    let enc_kind = classify_encoding(&spec.encoding);
    let delimiter_byte = single_ascii_byte(&spec.delimiter, b',');
    let quote_byte = optional_ascii_byte(&spec.quote_char);
    let escape_byte = optional_ascii_byte(&spec.escape_char);

    // UTF-16 is not ASCII-superset, and GB18030 trail bytes (0x30..0xFE) could collide with
    // custom quote/escape bytes >= 0x30. Stream-transcode those to UTF-8 BEFORE chunk splitting;
    // standard UTF-8 / GB18030(quote='"') / Latin1 split raw bytes directly and decode in parallel!
    let needs_pre_transcode = match enc_kind {
        SourceEncodingKind::Utf16Le | SourceEncodingKind::Utf16Be => true,
        SourceEncodingKind::Gb18030 => quote_byte >= 0x30 || (escape_byte >= 0x30 && escape_byte != quote_byte),
        _ => false,
    };

    let (mut reader, worker_enc, strip_utf8_bom): (Box<dyn Read + Send>, SourceEncodingKind, bool) =
        if needs_pre_transcode {
            let (enc, auto_bom) = match enc_kind {
                SourceEncodingKind::Utf16Be => (UTF_16BE, true),
                SourceEncodingKind::Utf16Le => (UTF_16LE, true),
                SourceEncodingKind::Gb18030 => (GB18030, false),
                SourceEncodingKind::Latin1 => (WINDOWS_1252, false),
                SourceEncodingKind::Utf8 => (UTF_8, false),
            };
            (
                Box::new(StreamingUtf8Transcoder::new(raw_reader, enc, auto_bom)),
                SourceEncodingKind::Utf8,
                true,
            )
        } else {
            (
                raw_reader,
                enc_kind,
                matches!(enc_kind, SourceEncodingKind::Utf8),
            )
        };

    let records_to_skip = spec.skip_rows + if spec.has_header { 1 } else { 0 };
    let leftover = skip_bom_and_leading_records(
        reader.as_mut(),
        strip_utf8_bom,
        records_to_skip,
        quote_byte,
        escape_byte,
        cancel,
    )?;

    let cpu_cnt = thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4);
    let parse_workers = cpu_cnt.clamp(2, 8);
    let raw_split_bytes = chunk_bytes.clamp(1024 * 1024, 6 * 1024 * 1024);
    let (warmup_bytes, warmup_chunks) = if enable_warmup && fanout_writers > 1 {
        let wb = (raw_split_bytes / 4).clamp(256 * 1024, 1024 * 1024);
        (wb, fanout_writers.saturating_mul(2).clamp(2, 16))
    } else {
        (raw_split_bytes, 0)
    };

    // Fast path for small files (< 2 MB): parse inline on caller thread without spawning a pool
    if spec.file_size_bytes > 0 && spec.file_size_bytes < 2 * 1024 * 1024 && spec.compression == "none" {
        let mut splitter = QuoteAwareCsvSplitter::new(
            raw_split_bytes,
            warmup_bytes,
            warmup_chunks,
            quote_byte,
            escape_byte,
            false,
        );
        let mut emit_inline = |raw_chunk: Vec<u8>, _est_rows: u64| -> Result<(), String> {
            let (pg_bytes, rows) = parse_and_project_csv_chunk(
                &raw_chunk,
                worker_enc,
                spec,
                delimiter_byte,
                quote_byte,
                escape_byte,
                masker.as_ref(),
            )?;
            if rows > 0 && !pg_bytes.is_empty() {
                on_chunk(pg_bytes, rows)?;
            }
            Ok(())
        };
        if !leftover.is_empty() {
            splitter.push(&leftover, &mut emit_inline)?;
        }
        let mut io_buf = vec![0u8; RAW_READ_BUF_BYTES];
        loop {
            if cancel.is_aborted() {
                return Err("任务已强行中止".to_string());
            }
            if shard_cancel.is_aborted() {
                return Err("目标写入通道发生异常，已中止 CSV 读取".to_string());
            }
            let n = reader
                .read(&mut io_buf)
                .map_err(|e| format!("读取 CSV 文件失败: {}", e))?;
            if n == 0 {
                break;
            }
            splitter.push(&io_buf[..n], &mut emit_inline)?;
        }
        return splitter.finish(&mut emit_inline);
    }

    // Parallel multi-core path:
    // Reader thread -> raw_tx -> P parallel parser/transcoder workers -> out_tx -> caller thread on_chunk()
    let (raw_tx, raw_rx) = bounded::<Vec<u8>>(parse_workers * 2);
    let (out_tx, out_rx) = bounded::<(Vec<u8>, u64)>(parse_workers * 2);
    let failed_flag = Arc::new(AtomicBool::new(false));
    let first_err: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));

    let record_err = |slot: &Arc<Mutex<Option<String>>>, flag: &Arc<AtomicBool>, msg: String| {
        if let Ok(mut g) = slot.lock() {
            if g.is_none() {
                *g = Some(msg);
            }
        }
        flag.store(true, Ordering::SeqCst);
    };

    let mut worker_handles = Vec::with_capacity(parse_workers);
    let spec_arc = Arc::new(spec.clone());
    for _ in 0..parse_workers {
        let rx = raw_rx.clone();
        let tx = out_tx.clone();
        let sp = spec_arc.clone();
        let m_opt = masker.clone();
        let c_w = cancel.clone();
        let sc_w = shard_cancel.clone();
        let ff_w = failed_flag.clone();
        let fe_w = first_err.clone();
        worker_handles.push(thread::spawn(move || {
            while let Ok(raw_chunk) = rx.recv() {
                if c_w.is_aborted() || sc_w.is_aborted() || ff_w.load(Ordering::SeqCst) {
                    break;
                }
                match parse_and_project_csv_chunk(
                    &raw_chunk,
                    worker_enc,
                    &sp,
                    delimiter_byte,
                    quote_byte,
                    escape_byte,
                    m_opt.as_ref(),
                ) {
                    Ok((pg_bytes, rows)) => {
                        if rows > 0 && !pg_bytes.is_empty() && tx.send((pg_bytes, rows)).is_err() {
                            break;
                        }
                    }
                    Err(e) => {
                        record_err(&fe_w, &ff_w, e);
                        break;
                    }
                }
            }
        }));
    }
    drop(raw_rx);
    drop(out_tx);

    // Spawn producer thread reading & splitting the file stream while caller thread drains out_rx into `on_chunk`
    let c_r = cancel.clone();
    let sc_r = shard_cancel.clone();
    let ff_r = failed_flag.clone();
    let fe_r = first_err.clone();
    let producer_handle = thread::spawn(move || {
        let mut splitter = QuoteAwareCsvSplitter::new(
            raw_split_bytes,
            warmup_bytes,
            warmup_chunks,
            quote_byte,
            escape_byte,
            false,
        );
        let mut send_raw = |raw_chunk: Vec<u8>, _est_rows: u64| -> Result<(), String> {
            if c_r.is_aborted() {
                return Err("任务已强行中止".to_string());
            }
            if sc_r.is_aborted() || ff_r.load(Ordering::SeqCst) {
                return Err("__STOP__".to_string());
            }
            raw_tx
                .send(raw_chunk)
                .map_err(|_| "__STOP__".to_string())
        };
        let res = (|| -> Result<(), String> {
            if !leftover.is_empty() {
                splitter.push(&leftover, &mut send_raw)?;
            }
            let mut io_buf = vec![0u8; RAW_READ_BUF_BYTES];
            loop {
                if c_r.is_aborted() {
                    return Err("任务已强行中止".to_string());
                }
                if sc_r.is_aborted() || ff_r.load(Ordering::SeqCst) {
                    return Ok(());
                }
                let n = reader
                    .read(&mut io_buf)
                    .map_err(|e| format!("读取 CSV 文件失败: {}", e))?;
                if n == 0 {
                    break;
                }
                splitter.push(&io_buf[..n], &mut send_raw)?;
            }
            splitter.finish(&mut send_raw)
        })();
        if let Err(e) = res {
            if e != "__STOP__" {
                record_err(&fe_r, &ff_r, e);
            }
        }
        drop(raw_tx);
    });

    let mut sink_err: Option<String> = None;
    while let Ok((pg_bytes, rows)) = out_rx.recv() {
        if cancel.is_aborted() {
            sink_err = Some("任务已强行中止".to_string());
            failed_flag.store(true, Ordering::SeqCst);
            break;
        }
        if shard_cancel.is_aborted() {
            sink_err = Some("目标写入通道发生异常，已中止 CSV 读取".to_string());
            failed_flag.store(true, Ordering::SeqCst);
            break;
        }
        if failed_flag.load(Ordering::SeqCst) {
            break;
        }
        if let Err(e) = on_chunk(pg_bytes, rows) {
            sink_err = Some(e);
            failed_flag.store(true, Ordering::SeqCst);
            break;
        }
    }
    drop(out_rx);

    let _ = producer_handle.join();
    for h in worker_handles {
        let _ = h.join();
    }

    if let Some(e) = sink_err {
        return Err(e);
    }
    if let Ok(g) = first_err.lock() {
        if let Some(ref e) = *g {
            return Err(e.clone());
        }
    }
    if cancel.is_aborted() {
        return Err("任务已强行中止".to_string());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::masking::for_each_pg_csv_row;
    use crate::protocol::{ColumnMappingSpec, CsvColumnSpec};
    use flate2::write::GzEncoder;
    use flate2::Compression;
    use std::io::Write;

    fn temp_test_file(name: &str, content: &[u8]) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join("dataog_csv_unit_tests");
        let _ = std::fs::create_dir_all(&dir);
        let p = dir.join(format!("{}_{}", std::process::id(), name));
        std::fs::write(&p, content).unwrap();
        p
    }

    #[test]
    fn test_zero_parse_utf8_bom_blank_lines_and_multiline_quotes() {
        let mut raw = vec![0xEF, 0xBB, 0xBF];
        raw.extend_from_slice(b"id,name,memo\r\n");
        raw.extend_from_slice(b"1,\"Alice\",\"line1\nline2\"\r\n");
        raw.extend_from_slice(b"\r\n");
        raw.extend_from_slice(b"2,\"Bob \"\"B\"\"\",ok\x00val\n");
        raw.extend_from_slice(b"3,Charlie,no_trailing_nl");
        let p = temp_test_file("zero_parse.csv", &raw);

        let spec = CsvSourceSpec {
            file_path: p.to_string_lossy().to_string(),
            compression: "none".to_string(),
            encoding: "utf-8-sig".to_string(),
            delimiter: ",".to_string(),
            quote_char: "\"".to_string(),
            escape_char: String::new(),
            has_header: true,
            skip_rows: 0,
            null_values: vec![],
            empty_as_null: true,
            trim_whitespace: false,
            source_col_count: 3,
            projections: vec![
                CsvColumnSpec { csv_index: Some(0), target_column: "id".into(), constant_value: None, constant_is_null: false },
                CsvColumnSpec { csv_index: Some(1), target_column: "name".into(), constant_value: None, constant_is_null: false },
                CsvColumnSpec { csv_index: Some(2), target_column: "memo".into(), constant_value: None, constant_is_null: false },
            ],
            file_size_bytes: raw.len() as u64,
            multiline_quoted: true,
            zero_parse_eligible: true,
        };

        let opts = resolve_zero_parse_copy_opts(&spec, true, false).expect("should be zero-parse eligible");
        assert_eq!(opts.delimiter, b',');
        assert_eq!(opts.null_str, "");

        let cancel = CancelCoordinator::new();
        let sc = CancelCoordinator::new();
        let mut collected = Vec::new();
        let mut total_rows = 0u64;
        stream_csv_zero_parse(&spec, 4096, 4, true, &cancel, &sc, |bytes, rows| {
            collected.extend_from_slice(&bytes);
            total_rows += rows;
            Ok(())
        })
        .unwrap();

        assert_eq!(total_rows, 3);
        let text = String::from_utf8(collected).unwrap();
        assert!(!text.contains('\0'));
        assert!(!text.starts_with("id,name"));
        assert!(text.contains("line1\nline2"));
        assert!(text.ends_with("no_trailing_nl\n"));
        let _ = std::fs::remove_file(&p);
    }

    #[test]
    fn test_multicore_gb18030_pipe_delim_subset_constant_and_masking() {
        // Encode Chinese CSV in GB18030 with pipe delimiter, column subset/reorder, constant partition col, and phone masking
        let utf8_csv = "备注|姓名|手机号|金额\n说明1|张三|13812348899|100.50\nNULL|李四|13900001111|\n";
        let (gb_bytes, _, _) = GB18030.encode(utf8_csv);
        let p = temp_test_file("gbk_pipe.csv", &gb_bytes);

        let spec = CsvSourceSpec {
            file_path: p.to_string_lossy().to_string(),
            compression: "none".to_string(),
            encoding: "gb18030".to_string(),
            delimiter: "|".to_string(),
            quote_char: "\"".to_string(),
            escape_char: String::new(),
            has_header: true,
            skip_rows: 0,
            null_values: vec!["NULL".into()],
            empty_as_null: true,
            trim_whitespace: true,
            source_col_count: 4,
            projections: vec![
                CsvColumnSpec { csv_index: Some(1), target_column: "cust_name".into(), constant_value: None, constant_is_null: false },
                CsvColumnSpec { csv_index: Some(2), target_column: "mobile".into(), constant_value: None, constant_is_null: false },
                CsvColumnSpec { csv_index: Some(3), target_column: "amt".into(), constant_value: None, constant_is_null: false },
                CsvColumnSpec { csv_index: None, target_column: "dt".into(), constant_value: Some("2026-12-22".into()), constant_is_null: false },
            ],
            file_size_bytes: 5 * 1024 * 1024, // force parallel pool path
            multiline_quoted: false,
            zero_parse_eligible: false,
        };

        let mappings = vec![
            ColumnMappingSpec { source_column: "姓名".into(), target_column: "cust_name".into(), source_type: "".into(), target_type: "".into(), keep: true, mask_rule: "name".into() },
            ColumnMappingSpec { source_column: "手机号".into(), target_column: "mobile".into(), source_type: "".into(), target_type: "".into(), keep: true, mask_rule: "phone".into() },
            ColumnMappingSpec { source_column: "金额".into(), target_column: "amt".into(), source_type: "".into(), target_type: "".into(), keep: true, mask_rule: "none".into() },
        ];
        let masker = RowMasker::compile(&mappings, "salt").unwrap();
        let cancel = CancelCoordinator::new();
        let sc = CancelCoordinator::new();
        let mut all_rows: Vec<Vec<Option<String>>> = Vec::new();
        let mut total_rows = 0u64;
        stream_csv_multicore_to_pg_csv(&spec, masker, 1024 * 1024, 4, false, &cancel, &sc, |bytes, r| {
            total_rows += r;
            for_each_pg_csv_row(&bytes, |row| {
                all_rows.push(row);
                Ok(())
            })
        })
        .unwrap();

        assert_eq!(total_rows, 2);
        assert_eq!(all_rows.len(), 2);
        all_rows.sort_by(|a, b| a[1].cmp(&b[1]));
        assert_eq!(all_rows[0][0].as_deref(), Some("张*"));
        assert_eq!(all_rows[0][1].as_deref(), Some("138****8899"));
        assert_eq!(all_rows[0][2].as_deref(), Some("100.50"));
        assert_eq!(all_rows[0][3].as_deref(), Some("2026-12-22"));
        assert_eq!(all_rows[1][0].as_deref(), Some("李*"));
        assert_eq!(all_rows[1][1].as_deref(), Some("139****1111"));
        assert_eq!(all_rows[1][2], None); // empty -> NULL
        assert_eq!(all_rows[1][3].as_deref(), Some("2026-12-22"));
        let _ = std::fs::remove_file(&p);
    }

    #[test]
    fn test_gzip_utf16le_and_skip_rows() {
        let text = "banner line 1\nbanner line 2\nid\tval\n10\t上海\n20\t\\N\n";
        let mut utf16 = vec![0xFFu8, 0xFEu8];
        for cu in text.encode_utf16() {
            utf16.extend_from_slice(&cu.to_le_bytes());
        }
        let mut gz = GzEncoder::new(Vec::new(), Compression::fast());
        gz.write_all(&utf16).unwrap();
        let gz_bytes = gz.finish().unwrap();
        let p = temp_test_file("utf16.tsv.gz", &gz_bytes);

        let spec = CsvSourceSpec {
            file_path: p.to_string_lossy().to_string(),
            compression: "gzip".to_string(),
            encoding: "utf-16le".to_string(),
            delimiter: "\t".to_string(),
            quote_char: "\"".to_string(),
            escape_char: String::new(),
            has_header: true,
            skip_rows: 2,
            null_values: vec!["\\N".into()],
            empty_as_null: true,
            trim_whitespace: false,
            source_col_count: 2,
            projections: vec![
                CsvColumnSpec { csv_index: Some(0), target_column: "id".into(), constant_value: None, constant_is_null: false },
                CsvColumnSpec { csv_index: Some(1), target_column: "val".into(), constant_value: None, constant_is_null: false },
            ],
            file_size_bytes: gz_bytes.len() as u64,
            multiline_quoted: false,
            zero_parse_eligible: false,
        };

        let cancel = CancelCoordinator::new();
        let sc = CancelCoordinator::new();
        let mut all_rows: Vec<Vec<Option<String>>> = Vec::new();
        stream_csv_multicore_to_pg_csv(&spec, None, 1024 * 1024, 2, false, &cancel, &sc, |bytes, _| {
            for_each_pg_csv_row(&bytes, |row| {
                all_rows.push(row);
                Ok(())
            })
        })
        .unwrap();

        assert_eq!(all_rows.len(), 2);
        assert_eq!(all_rows[0], vec![Some("10".into()), Some("上海".into())]);
        assert_eq!(all_rows[1], vec![Some("20".into()), None]);
        let _ = std::fs::remove_file(&p);
    }
}
