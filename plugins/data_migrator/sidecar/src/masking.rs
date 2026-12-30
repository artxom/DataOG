//! Streaming compliance masking operators (100% parity with backend/masking.py)
//! and RFC-4180 quote-aware CSV chunk splitter for zero-parse COPY pipelines.

use crate::protocol::ColumnMappingSpec;
use sha2::{Digest, Sha256};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MaskRule {
    None,
    Phone,
    IdCard,
    BankCard,
    Name,
    HashSalt,
    CtrlClean,
}

impl MaskRule {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_lowercase().as_str() {
            "" | "none" => Ok(MaskRule::None),
            "phone" => Ok(MaskRule::Phone),
            "id_card" => Ok(MaskRule::IdCard),
            "bank_card" => Ok(MaskRule::BankCard),
            "name" => Ok(MaskRule::Name),
            "hash_salt" => Ok(MaskRule::HashSalt),
            "ctrl_clean" => Ok(MaskRule::CtrlClean),
            other => Err(format!("不支持的脱敏算子: {}", other)),
        }
    }
}

pub fn mask_phone(val: &str) -> String {
    let s = val.trim();
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    if n >= 7 {
        let head: String = chars[..3].iter().collect();
        let tail: String = chars[n - 4..].iter().collect();
        let stars = "*".repeat((n - 7).max(4));
        format!("{}{}{}", head, stars, tail)
    } else if n >= 3 {
        let stars = "*".repeat(n - 2);
        format!("{}{}{}", chars[0], stars, chars[n - 1])
    } else {
        "*".repeat(n)
    }
}

pub fn mask_id_or_bank_card(val: &str) -> String {
    let s = val.trim();
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    if n >= 12 {
        let head: String = chars[..6].iter().collect();
        let tail: String = chars[n - 4..].iter().collect();
        let stars = "*".repeat(n - 10);
        format!("{}{}{}", head, stars, tail)
    } else if n >= 6 {
        let head: String = chars[..2].iter().collect();
        let tail: String = chars[n - 2..].iter().collect();
        let stars = "*".repeat(n - 4);
        format!("{}{}{}", head, stars, tail)
    } else {
        "*".repeat(n)
    }
}

pub fn mask_name(val: &str) -> String {
    let s = val.trim();
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    if n == 0 {
        String::new()
    } else if n == 1 {
        "*".to_string()
    } else {
        format!("{}{}", chars[0], "*".repeat(n - 1))
    }
}

pub fn mask_hash_salt(val: &str, salt: &str) -> String {
    let eff_salt = if salt.is_empty() {
        "dataog-migrator"
    } else {
        salt
    };
    let mut hasher = Sha256::new();
    hasher.update(eff_salt.as_bytes());
    hasher.update(b":");
    hasher.update(val.as_bytes());
    let digest = hasher.finalize();
    let mut hex = String::with_capacity(24);
    for b in &digest[..12] {
        use std::fmt::Write;
        let _ = write!(&mut hex, "{:02x}", b);
    }
    hex
}

pub fn clean_control_chars(val: &str) -> String {
    val.chars()
        .filter(|&c| {
            let u = c as u32;
            !((u <= 0x08) || u == 0x0B || u == 0x0C || (0x0E..=0x1F).contains(&u) || u == 0x7F)
        })
        .collect()
}

#[derive(Clone)]
pub struct RowMasker {
    active_rules: Vec<(usize, MaskRule)>,
    salt: String,
    clean_nul: bool,
}

impl RowMasker {
    pub fn compile(mappings: &[ColumnMappingSpec], salt: &str) -> Result<Option<Self>, String> {
        let mut active_rules = Vec::new();
        let mut idx = 0usize;
        for c in mappings {
            if !c.keep {
                continue;
            }
            let rule = MaskRule::parse(&c.mask_rule)?;
            if rule != MaskRule::None {
                active_rules.push((idx, rule));
            }
            idx += 1;
        }
        if active_rules.is_empty() {
            return Ok(None);
        }
        Ok(Some(Self {
            active_rules,
            salt: salt.to_string(),
            clean_nul: true,
        }))
    }

    pub fn apply_to_row(&self, row: &mut [Option<String>]) {
        if self.clean_nul {
            for s in row.iter_mut().flatten() {
                if s.contains('\0') {
                    *s = s.replace('\0', "");
                }
            }
        }
        for (idx, rule) in &self.active_rules {
            if let Some(Some(s)) = row.get_mut(*idx) {
                *s = match rule {
                    MaskRule::None => continue,
                    MaskRule::Phone => mask_phone(s),
                    MaskRule::IdCard | MaskRule::BankCard => mask_id_or_bank_card(s),
                    MaskRule::Name => mask_name(s),
                    MaskRule::HashSalt => mask_hash_salt(s, &self.salt),
                    MaskRule::CtrlClean => clean_control_chars(s),
                };
            }
        }
    }

    /// Fast borrowed single-cell masking returning `Cow<'a, str>` with zero heap allocation
    /// when a column has no active mask rule and no NUL bytes.
    #[inline]
    pub fn mask_cell_borrowed<'a>(&self, col_idx: usize, val: &'a str) -> std::borrow::Cow<'a, str> {
        let mut cur: std::borrow::Cow<'a, str> = if self.clean_nul && val.as_bytes().contains(&0) {
            std::borrow::Cow::Owned(val.replace('\0', ""))
        } else {
            std::borrow::Cow::Borrowed(val)
        };
        for (idx, rule) in &self.active_rules {
            if *idx == col_idx {
                let masked = match rule {
                    MaskRule::None => return cur,
                    MaskRule::Phone => mask_phone(&cur),
                    MaskRule::IdCard | MaskRule::BankCard => mask_id_or_bank_card(&cur),
                    MaskRule::Name => mask_name(&cur),
                    MaskRule::HashSalt => mask_hash_salt(&cur, &self.salt),
                    MaskRule::CtrlClean => clean_control_chars(&cur),
                };
                cur = std::borrow::Cow::Owned(masked);
                break;
            }
        }
        cur
    }

    /// Transform a PostgreSQL COPY CSV chunk (`NULL '\N'`) in memory, returning transformed COPY CSV bytes & exact row count.
    /// Preserves distinction between unquoted `\N` (SQL NULL) and quoted `"\N"` (literal string `\N`).
    pub fn transform_pg_csv_chunk(&self, raw_csv: &[u8]) -> Result<(Vec<u8>, u64), String> {
        let mut out = Vec::with_capacity(raw_csv.len() + 256);
        let mut row_count = 0u64;
        for_each_pg_csv_row(raw_csv, |row| {
            let mut cells = row;
            self.apply_to_row(&mut cells);
            write_pg_csv_row(&mut out, &cells);
            row_count += 1;
            Ok(())
        })?;
        Ok((out, row_count))
    }
}

/// Exact RFC-4180 PostgreSQL `COPY (FORMAT csv, NULL '\N')` parser.
/// Accurately distinguishes unquoted `\N` (SQL NULL -> `None`) from quoted `"\N"` (literal text -> `Some("\\N")`),
/// and handles embedded `\n`, `\r\n`, and escaped `""` quotes without corrupting data.
pub fn for_each_pg_csv_row<F>(data: &[u8], mut on_row: F) -> Result<(), String>
where
    F: FnMut(Vec<Option<String>>) -> Result<(), String>,
{
    let n = data.len();
    let mut i = 0usize;
    let mut field_buf: Vec<u8> = Vec::with_capacity(256);

    while i < n {
        // Skip empty trailing newline-only lines if any at EOF
        if data[i] == b'\n' || data[i] == b'\r' {
            if data[i] == b'\r' && i + 1 < n && data[i + 1] == b'\n' {
                i += 2;
            } else {
                i += 1;
            }
            continue;
        }
        let mut row: Vec<Option<String>> = Vec::new();
        loop {
            field_buf.clear();
            let was_quoted = if i < n && data[i] == b'"' {
                i += 1;
                while i < n {
                    if data[i] == b'"' {
                        if i + 1 < n && data[i + 1] == b'"' {
                            field_buf.push(b'"');
                            i += 2;
                        } else {
                            i += 1;
                            break;
                        }
                    } else {
                        field_buf.push(data[i]);
                        i += 1;
                    }
                }
                true
            } else {
                while i < n && data[i] != b',' && data[i] != b'\n' && data[i] != b'\r' {
                    field_buf.push(data[i]);
                    i += 1;
                }
                false
            };

            if !was_quoted && field_buf.as_slice() == b"\\N" {
                row.push(None);
            } else {
                row.push(Some(String::from_utf8_lossy(&field_buf).into_owned()));
            }

            if i < n && data[i] == b',' {
                i += 1;
                continue;
            }
            if i < n && data[i] == b'\r' {
                i += 1;
                if i < n && data[i] == b'\n' {
                    i += 1;
                }
            } else if i < n && data[i] == b'\n' {
                i += 1;
            }
            break;
        }
        on_row(row)?;
    }
    Ok(())
}

/// Zero-allocation-per-cell RFC-4180 PostgreSQL `COPY (FORMAT csv, NULL '\N')` parser.
/// Reuses a single flat UTF-8 scratch buffer and cell-span vector across all rows, passing
/// `&[Option<&str>]` to `on_row` with 100% parity to `for_each_pg_csv_row`.
pub fn for_each_pg_csv_row_borrowed<F>(data: &[u8], mut on_row: F) -> Result<(), String>
where
    F: FnMut(&[Option<&str>]) -> Result<(), String>,
{
    let n = data.len();
    let mut i = 0usize;
    let mut row_scratch: Vec<u8> = Vec::with_capacity(4096);
    let mut cell_spans: Vec<Option<(usize, usize)>> = Vec::with_capacity(64);

    while i < n {
        if data[i] == b'\n' || data[i] == b'\r' {
            if data[i] == b'\r' && i + 1 < n && data[i + 1] == b'\n' {
                i += 2;
            } else {
                i += 1;
            }
            continue;
        }
        row_scratch.clear();
        cell_spans.clear();
        loop {
            let start = row_scratch.len();
            let was_quoted = if i < n && data[i] == b'"' {
                i += 1;
                while i < n {
                    if data[i] == b'"' {
                        if i + 1 < n && data[i + 1] == b'"' {
                            row_scratch.push(b'"');
                            i += 2;
                        } else {
                            i += 1;
                            break;
                        }
                    } else {
                        row_scratch.push(data[i]);
                        i += 1;
                    }
                }
                true
            } else {
                let raw_start = i;
                while i < n && data[i] != b',' && data[i] != b'\n' && data[i] != b'\r' {
                    i += 1;
                }
                row_scratch.extend_from_slice(&data[raw_start..i]);
                false
            };

            let end = row_scratch.len();
            if !was_quoted && &row_scratch[start..end] == b"\\N" {
                row_scratch.truncate(start);
                cell_spans.push(None);
            } else {
                if std::str::from_utf8(&row_scratch[start..end]).is_err() {
                    let lossy = String::from_utf8_lossy(&row_scratch[start..end]).into_owned();
                    row_scratch.truncate(start);
                    row_scratch.extend_from_slice(lossy.as_bytes());
                }
                let final_end = row_scratch.len();
                cell_spans.push(Some((start, final_end)));
            }

            if i < n && data[i] == b',' {
                i += 1;
                continue;
            }
            if i < n && data[i] == b'\r' {
                i += 1;
                if i < n && data[i] == b'\n' {
                    i += 1;
                }
            } else if i < n && data[i] == b'\n' {
                i += 1;
            }
            break;
        }

        // Every non-NULL cell span in `row_scratch` is guaranteed valid UTF-8 on char boundaries.
        let row_str = std::str::from_utf8(&row_scratch).unwrap_or("");
        if cell_spans.len() <= 512 {
            let mut stack_refs: [Option<&str>; 512] = [None; 512];
            for (idx, span) in cell_spans.iter().enumerate() {
                if let Some((s, e)) = *span {
                    stack_refs[idx] = Some(row_str.get(s..e).unwrap_or(""));
                }
            }
            on_row(&stack_refs[..cell_spans.len()])?;
        } else {
            let mut dyn_refs: Vec<Option<&str>> = Vec::with_capacity(cell_spans.len());
            for span in &cell_spans {
                match *span {
                    None => dyn_refs.push(None),
                    Some((s, e)) => {
                        dyn_refs.push(Some(row_str.get(s..e).unwrap_or("")));
                    }
                }
            }
            on_row(&dyn_refs)?;
        }
    }
    Ok(())
}

/// High-speed RFC-4180 quote-aware CSV byte accumulator & splitter.
/// Guarantees chunk splits happen strictly on unquoted `\n` boundaries and counts rows accurately
/// even when quoted text columns contain embedded newlines or escaped `""` quotes.
/// Supports progressive warmup chunking so parallel writers wake up immediately on medium tables.
pub struct CsvChunkSplitter {
    target_bytes: usize,
    warmup_bytes: usize,
    warmup_remaining: usize,
    buf: Vec<u8>,
    rows_in_buf: u64,
    in_quotes: bool,
}

impl CsvChunkSplitter {
    pub fn new(target_bytes: usize) -> Self {
        let cap = target_bytes.max(64 * 1024);
        Self {
            target_bytes: cap,
            warmup_bytes: cap,
            warmup_remaining: 0,
            buf: Vec::with_capacity(cap + 64 * 1024),
            rows_in_buf: 0,
            in_quotes: false,
        }
    }

    pub fn new_with_warmup(target_bytes: usize, warmup_bytes: usize, warmup_chunks: usize) -> Self {
        let cap = target_bytes.max(64 * 1024);
        let warm = warmup_bytes.max(64 * 1024).min(cap);
        Self {
            target_bytes: cap,
            warmup_bytes: warm,
            warmup_remaining: warmup_chunks,
            buf: Vec::with_capacity(warm + 64 * 1024),
            rows_in_buf: 0,
            in_quotes: false,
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

    /// Feed raw CSV wire bytes; invokes `emit(chunk_bytes, chunk_rows)` whenever current threshold
    /// is reached on a clean unquoted row boundary.
    pub fn push<F>(&mut self, data: &[u8], mut emit: F) -> Result<(), String>
    where
        F: FnMut(Vec<u8>, u64) -> Result<(), String>,
    {
        if data.is_empty() {
            return Ok(());
        }
        let mut start = 0usize;
        for (i, &b) in data.iter().enumerate() {
            if b == b'"' {
                self.in_quotes = !self.in_quotes;
            } else if b == b'\n' && !self.in_quotes {
                self.rows_in_buf += 1;
                let threshold = self.current_threshold();
                if self.buf.len() + (i + 1 - start) >= threshold {
                    self.buf.extend_from_slice(&data[start..=i]);
                    if self.warmup_remaining > 0 {
                        self.warmup_remaining -= 1;
                    }
                    let next_cap = self.current_threshold() + 64 * 1024;
                    let chunk = std::mem::replace(&mut self.buf, Vec::with_capacity(next_cap));
                    let rows = self.rows_in_buf;
                    self.rows_in_buf = 0;
                    emit(chunk, rows)?;
                    start = i + 1;
                }
            }
        }
        if start < data.len() {
            self.buf.extend_from_slice(&data[start..]);
        }
        Ok(())
    }

    /// Flush any remaining buffered rows at EOF.
    pub fn finish<F>(mut self, mut emit: F) -> Result<(), String>
    where
        F: FnMut(Vec<u8>, u64) -> Result<(), String>,
    {
        if !self.buf.is_empty() {
            // If trailing record lacked final newline and has non-whitespace content, count it too.
            if !self.buf.ends_with(b"\n") {
                let tail_start = self
                    .buf
                    .iter()
                    .rposition(|&b| b == b'\n')
                    .map(|p| p + 1)
                    .unwrap_or(0);
                if !self.buf[tail_start..].iter().all(|b| b.is_ascii_whitespace()) {
                    self.rows_in_buf += 1;
                }
            }
            if self.rows_in_buf > 0 {
                let rows = self.rows_in_buf;
                emit(self.buf, rows)?;
            }
        }
        Ok(())
    }
}

/// Encode a single cell directly from borrowed wire bytes into RFC-4180 PG CSV format (`\N` for NULL)
/// with zero heap allocation on valid UTF-8.
#[inline]
pub fn write_pg_csv_cell_bytes(out: &mut Vec<u8>, is_first: bool, num_cols: usize, cell: Option<&[u8]>) {
    if !is_first {
        out.push(b',');
    }
    match cell {
        None => out.extend_from_slice(br"\N"),
        Some(raw) => {
            let emit_str = |dst: &mut Vec<u8>, s_bytes: &[u8]| {
                let needs_quote = (num_cols == 1 && s_bytes.is_empty())
                    || s_bytes == br"\N"
                    || s_bytes
                        .iter()
                        .any(|&b| b == b',' || b == b'"' || b == b'\n' || b == b'\r');
                if !needs_quote {
                    dst.extend_from_slice(s_bytes);
                } else {
                    dst.push(b'"');
                    for &b in s_bytes {
                        if b == b'"' {
                            dst.push(b'"');
                        }
                        dst.push(b);
                    }
                    dst.push(b'"');
                }
            };
            match std::str::from_utf8(raw) {
                Ok(s) => emit_str(out, s.as_bytes()),
                Err(_) => {
                    let lossy = String::from_utf8_lossy(raw);
                    emit_str(out, lossy.as_bytes());
                }
            }
        }
    }
}

/// Encode a single row of optional strings into RFC-4180 CSV line using `\N` for NULL (PG COPY csv format).
pub fn write_pg_csv_row(out: &mut Vec<u8>, row: &[Option<String>]) {
    let n = row.len();
    for (i, cell) in row.iter().enumerate() {
        write_pg_csv_cell_bytes(out, i == 0, n, cell.as_deref().map(|s| s.as_bytes()));
    }
    out.push(b'\n');
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_masking_parity() {
        assert_eq!(mask_phone("13812348899"), "138****8899");
        assert_eq!(mask_id_or_bank_card("110101199001011234"), "110101********1234");
        assert_eq!(mask_name("张三"), "张*");
        assert_eq!(mask_name("欧阳修"), "欧**");
        let h = mask_hash_salt("hello", "dataog-migrator");
        assert_eq!(h.len(), 24);
        assert_eq!(clean_control_chars("ab\x00c\x07d\ne"), "abcd\ne");
    }

    #[test]
    fn test_csv_splitter_handles_embedded_newlines_and_quotes() {
        let data = b"1,\"hello\nworld\",\"a\"\"b\"\n2,normal,val\n3,\"multi\nline\n\ntext\",z\n";
        let mut splitter = CsvChunkSplitter::new(10);
        let mut total_rows = 0u64;
        let mut reconstructed = Vec::new();
        splitter
            .push(data, |chunk, rows| {
                total_rows += rows;
                reconstructed.extend_from_slice(&chunk);
                Ok(())
            })
            .unwrap();
        splitter
            .finish(|chunk, rows| {
                total_rows += rows;
                reconstructed.extend_from_slice(&chunk);
                Ok(())
            })
            .unwrap();
        assert_eq!(total_rows, 3);
        assert_eq!(reconstructed, data);
    }

    #[test]
    fn test_pg_csv_parser_distinguishes_null_vs_quoted_backslash_n() {
        let raw = b"1,\\N,\"\\N\",\"a\"\"b\",,13812348899\n";
        let mut parsed = Vec::new();
        for_each_pg_csv_row(raw, |r| {
            parsed.push(r);
            Ok(())
        })
        .unwrap();
        assert_eq!(parsed.len(), 1);
        assert_eq!(
            parsed[0],
            vec![
                Some("1".to_string()),
                None,
                Some(r"\N".to_string()),
                Some("a\"b".to_string()),
                Some(String::new()),
                Some("13812348899".to_string()),
            ]
        );

        let mappings = vec![
            ColumnMappingSpec {
                source_column: "id".to_string(),
                target_column: "id".to_string(),
                source_type: "".to_string(),
                target_type: "".to_string(),
                keep: true,
                mask_rule: "none".to_string(),
            },
            ColumnMappingSpec {
                source_column: "a".to_string(),
                target_column: "a".to_string(),
                source_type: "".to_string(),
                target_type: "".to_string(),
                keep: true,
                mask_rule: "none".to_string(),
            },
            ColumnMappingSpec {
                source_column: "b".to_string(),
                target_column: "b".to_string(),
                source_type: "".to_string(),
                target_type: "".to_string(),
                keep: true,
                mask_rule: "none".to_string(),
            },
            ColumnMappingSpec {
                source_column: "c".to_string(),
                target_column: "c".to_string(),
                source_type: "".to_string(),
                target_type: "".to_string(),
                keep: true,
                mask_rule: "none".to_string(),
            },
            ColumnMappingSpec {
                source_column: "d".to_string(),
                target_column: "d".to_string(),
                source_type: "".to_string(),
                target_type: "".to_string(),
                keep: true,
                mask_rule: "none".to_string(),
            },
            ColumnMappingSpec {
                source_column: "phone".to_string(),
                target_column: "phone".to_string(),
                source_type: "".to_string(),
                target_type: "".to_string(),
                keep: true,
                mask_rule: "phone".to_string(),
            },
        ];
        let masker = RowMasker::compile(&mappings, "salt").unwrap().unwrap();
        let (out, cnt) = masker.transform_pg_csv_chunk(raw).unwrap();
        assert_eq!(cnt, 1);
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "1,\\N,\"\\N\",\"a\"\"b\",,138****8899\n"
        );
    }

    #[test]
    fn test_single_column_empty_string_roundtrip() {
        let mut encoded = Vec::new();
        write_pg_csv_row(&mut encoded, &[Some(String::new())]);
        write_pg_csv_row(&mut encoded, &[None]);
        assert_eq!(String::from_utf8_lossy(&encoded), "\"\"\n\\N\n");
        let mut parsed = Vec::new();
        for_each_pg_csv_row(&encoded, |r| {
            parsed.push(r);
            Ok(())
        })
        .unwrap();
        assert_eq!(parsed, vec![vec![Some(String::new())], vec![None]]);
    }

    #[test]
    fn test_for_each_pg_csv_row_borrowed_parity_and_wide_table() {
        let mut raw = Vec::new();
        raw.extend_from_slice(b"1,\\N,\"\\N\",\"a\"\"b,c\nd\",,plain_utf8_\xE4\xB8\xAD\xE6\x96\x87\r\n");
        raw.extend_from_slice(b"\"\"\n");
        raw.extend_from_slice(b"\\N\n");
        raw.extend_from_slice(b"bad_utf8_\xff\xfe,ok\n");
        // Wide 300-column row (zero-alloc stack fast path <= 512 cols)
        let wide_line = (0..300)
            .map(|i| if i % 7 == 0 { "\\N".to_string() } else { format!("c{}", i) })
            .collect::<Vec<_>>()
            .join(",");
        raw.extend_from_slice(wide_line.as_bytes());
        raw.push(b'\n');
        // Ultra-wide >512-column row (600 cols) exercising dynamic Vec fallback path
        let ultra_wide_line = (0..600)
            .map(|i| if i % 11 == 0 { "\\N".to_string() } else { format!("u{}", i) })
            .collect::<Vec<_>>()
            .join(",");
        raw.extend_from_slice(ultra_wide_line.as_bytes());
        raw.push(b'\n');

        let mut owned_rows: Vec<Vec<Option<String>>> = Vec::new();
        for_each_pg_csv_row(&raw, |r| {
            owned_rows.push(r);
            Ok(())
        })
        .unwrap();

        let mut borrowed_rows: Vec<Vec<Option<String>>> = Vec::new();
        for_each_pg_csv_row_borrowed(&raw, |r| {
            borrowed_rows.push(r.iter().map(|c| c.map(|s| s.to_string())).collect());
            Ok(())
        })
        .unwrap();

        assert_eq!(borrowed_rows, owned_rows);
        assert_eq!(borrowed_rows.len(), 6);
        assert_eq!(borrowed_rows[4].len(), 300);
        assert_eq!(borrowed_rows[5].len(), 600);
    }
}
