//! High-speed atomic `.dogarc` archive shard writer & reader (Zstd multi-threaded / Gzip / None)
//! with single-pass streaming SHA-256 verification.

use crate::masking::{for_each_pg_csv_row, write_pg_csv_row};
use crate::protocol::{ArchiveShardSpec, CancelCoordinator};
use flate2::read::GzDecoder;
use flate2::write::GzEncoder;
use flate2::Compression;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{self, BufReader, BufWriter, Read, Write};
use std::path::{Path, PathBuf};

struct HashingWriter<W: Write> {
    inner: W,
    hasher: Sha256,
    bytes_written: u64,
}

impl<W: Write> HashingWriter<W> {
    fn new(inner: W) -> Self {
        Self {
            inner,
            hasher: Sha256::new(),
            bytes_written: 0,
        }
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

impl<W: Write> Write for HashingWriter<W> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let n = self.inner.write(buf)?;
        self.hasher.update(&buf[..n]);
        self.bytes_written += n as u64;
        Ok(n)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.inner.flush()
    }
}

pub fn normalize_archive_compression(raw: &str) -> &'static str {
    match raw.trim().to_lowercase().as_str() {
        "none" => "none",
        "gzip" | "gz" => "gzip",
        _ => "zstd",
    }
}

enum CompEncoder {
    None(HashingWriter<BufWriter<File>>),
    Gzip(GzEncoder<HashingWriter<BufWriter<File>>>),
    Zstd(zstd::stream::write::Encoder<'static, HashingWriter<BufWriter<File>>>),
}

impl CompEncoder {
    fn write_all(&mut self, data: &[u8]) -> io::Result<()> {
        match self {
            CompEncoder::None(w) => w.write_all(data),
            CompEncoder::Gzip(w) => w.write_all(data),
            CompEncoder::Zstd(w) => w.write_all(data),
        }
    }

    fn finish(self) -> io::Result<(String, u64)> {
        let hw = match self {
            CompEncoder::None(w) => w,
            CompEncoder::Gzip(w) => w.finish()?,
            CompEncoder::Zstd(w) => w.finish()?,
        };
        let (mut bw, hex, size) = hw.finish()?;
        bw.flush()?;
        let file = bw.into_inner().map_err(|e| e.into_error())?;
        file.sync_all()?;
        Ok((hex, size))
    }
}

pub struct AtomicArchiveShardWriter {
    compression: &'static str,
    shard_idx: usize,
    filename: String,
    final_path: PathBuf,
    tmp_path: PathBuf,
    encoder: Option<CompEncoder>,
    rows_written: u64,
}

impl AtomicArchiveShardWriter {
    pub fn create(
        archive_dir: &str,
        table_slug: &str,
        shard_idx: usize,
        headers: &[String],
        compression_req: &str,
    ) -> Result<Self, String> {
        let dir = Path::new(archive_dir);
        fs::create_dir_all(dir).map_err(|e| format!("创建归档目录失败 ({}): {}", archive_dir, e))?;

        let comp = normalize_archive_compression(compression_req);
        let ext = match comp {
            "none" => ".csv",
            "gzip" => ".csv.gz",
            _ => ".csv.zst",
        };
        let filename = format!("{}__shard_{:05}{}", table_slug, shard_idx, ext);
        let final_path = dir.join(&filename);
        let tmp_path = dir.join(format!("{}.tmp", filename));

        let file = File::create(&tmp_path)
            .map_err(|e| format!("创建临时归档分片失败 ({}): {}", tmp_path.display(), e))?;
        let hw = HashingWriter::new(BufWriter::with_capacity(512 * 1024, file));

        let mut encoder = match comp {
            "none" => CompEncoder::None(hw),
            "gzip" => CompEncoder::Gzip(GzEncoder::new(hw, Compression::new(4))),
            _ => {
                let mut z = zstd::stream::write::Encoder::new(hw, 3)
                    .map_err(|e| format!("初始化 Zstd 压缩器失败: {}", e))?;
                let threads = std::thread::available_parallelism()
                    .map(|n| n.get().min(8) as u32)
                    .unwrap_or(2);
                if threads > 1 {
                    let _ = z.multithread(threads);
                }
                CompEncoder::Zstd(z)
            }
        };

        // Write RFC-4180 CSV header line
        let mut hdr_buf = Vec::new();
        {
            let mut wtr = csv::WriterBuilder::new()
                .has_headers(false)
                .from_writer(&mut hdr_buf);
            wtr.write_record(headers)
                .map_err(|e| format!("写入 CSV 表头失败: {}", e))?;
        }
        encoder
            .write_all(&hdr_buf)
            .map_err(|e| format!("写入归档表头失败: {}", e))?;

        Ok(Self {
            compression: comp,
            shard_idx,
            filename,
            final_path,
            tmp_path,
            encoder: Some(encoder),
            rows_written: 0,
        })
    }

    /// Write PG-format CSV chunk (`NULL '\N'`) converted cleanly to standard `.dogarc` CSV (empty field for NULL)
    /// so it remains 100% interoperable with Python `archive.py` and external CSV tools.
    pub fn write_pg_csv_chunk(&mut self, pg_csv: &[u8], row_hint: u64) -> Result<u64, String> {
        if pg_csv.is_empty() {
            return Ok(0);
        }
        let enc = self
            .encoder
            .as_mut()
            .ok_or_else(|| "归档写入器已关闭".to_string())?;

        // Fast path: if chunk does not contain `\N` at all, write raw RFC-4180 CSV bytes directly with ZERO parsing!
        if !contains_backslash_n(pg_csv) {
            enc.write_all(pg_csv)
                .map_err(|e| format!("写入归档数据失败: {}", e))?;
            self.rows_written += row_hint;
            return Ok(row_hint);
        }

        // Replace unquoted `\N` NULL sentinels with empty CSV fields while preserving literal quoted `"\N"`.
        let mut out = Vec::with_capacity(pg_csv.len());
        let mut rows = 0u64;
        {
            let mut wtr = csv::WriterBuilder::new()
                .has_headers(false)
                .from_writer(&mut out);
            for_each_pg_csv_row(pg_csv, |cells| {
                wtr.write_record(cells.iter().map(|c| c.as_deref().unwrap_or("")))
                    .map_err(|e| format!("归档 CSV 写出失败: {}", e))?;
                rows += 1;
                Ok(())
            })?;
        }
        enc.write_all(&out)
            .map_err(|e| format!("写入归档压缩流失败: {}", e))?;
        self.rows_written += rows;
        Ok(rows)
    }

    pub fn commit(mut self) -> Result<ArchiveShardSpec, String> {
        let enc = self
            .encoder
            .take()
            .ok_or_else(|| "归档写入器已关闭".to_string())?;
        let (sha256, bytes) = enc
            .finish()
            .map_err(|e| format!("落盘归档分片失败: {}", e))?;
        fs::rename(&self.tmp_path, &self.final_path)
            .map_err(|e| format!("原子重命名归档分片失败: {}", e))?;
        Ok(ArchiveShardSpec {
            shard_idx: self.shard_idx,
            file: self.filename.clone(),
            compression: self.compression.to_string(),
            rows: self.rows_written,
            bytes,
            sha256,
        })
    }
}

impl Drop for AtomicArchiveShardWriter {
    fn drop(&mut self) {
        if self.encoder.is_some() {
            // Uncommitted write -> remove temporary partial file!
            self.encoder = None;
            let _ = fs::remove_file(&self.tmp_path);
        }
    }
}

fn contains_backslash_n(data: &[u8]) -> bool {
    data.windows(2).any(|w| w == b"\\N")
}

fn sha256_file(path: &Path) -> Result<String, String> {
    let mut f = File::open(path).map_err(|e| format!("打开归档文件失败 ({}): {}", path.display(), e))?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 256 * 1024];
    loop {
        let n = f
            .read(&mut buf)
            .map_err(|e| format!("校验归档文件读取失败: {}", e))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    let d = hasher.finalize();
    let mut hex = String::with_capacity(64);
    for b in d {
        use std::fmt::Write as _;
        let _ = write!(&mut hex, "{:02x}", b);
    }
    Ok(hex)
}

/// Stream a `.dogarc` archive shard (zstd / gzip / none) into PG-CSV byte chunks (`NULL '\N'`),
/// projecting columns in the order requested by `select_source_cols` (or all archive headers if empty).
pub fn stream_archive_shard_to_pg_csv<F>(
    archive_dir: &str,
    shard: &ArchiveShardSpec,
    select_source_cols: &[String],
    target_chunk_bytes: usize,
    cancel: &CancelCoordinator,
    mut on_chunk: F,
) -> Result<Vec<String>, String>
where
    F: FnMut(Vec<u8>, u64) -> Result<(), String>,
{
    let fpath = Path::new(archive_dir).join(&shard.file);
    if !fpath.is_file() {
        return Err(format!("归档分片文件不存在: {}", fpath.display()));
    }
    if !shard.sha256.trim().is_empty() {
        let actual = sha256_file(&fpath)?;
        if !actual.eq_ignore_ascii_case(shard.sha256.trim()) {
            return Err(format!("归档分片 SHA-256 校验失败: {}", shard.file));
        }
    }

    let comp = if !shard.compression.trim().is_empty() {
        shard.compression.trim().to_lowercase()
    } else if shard.file.ends_with(".zst") {
        "zstd".to_string()
    } else if shard.file.ends_with(".gz") {
        "gzip".to_string()
    } else {
        "none".to_string()
    };

    let file = File::open(&fpath).map_err(|e| format!("打开归档分片失败: {}", e))?;
    let buf_file = BufReader::with_capacity(512 * 1024, file);
    let reader: Box<dyn Read> = match comp.as_str() {
        "zstd" => Box::new(
            zstd::stream::read::Decoder::new(buf_file)
                .map_err(|e| format!("初始化 Zstd 解压失败: {}", e))?,
        ),
        "gzip" => Box::new(GzDecoder::new(buf_file)),
        _ => Box::new(buf_file),
    };

    let mut rdr = csv::ReaderBuilder::new()
        .has_headers(true)
        .flexible(true)
        .from_reader(reader);
    let headers: Vec<String> = rdr
        .headers()
        .map_err(|e| format!("读取归档表头失败: {}", e))?
        .iter()
        .map(|s| s.to_string())
        .collect();

    // Build projection index map so dropped/reordered/renamed columns restore accurately.
    let col_indices: Vec<Option<usize>> = if select_source_cols.is_empty() {
        (0..headers.len()).map(Some).collect()
    } else {
        select_source_cols
            .iter()
            .map(|wanted| {
                headers
                    .iter()
                    .position(|h| h == wanted)
                    .or_else(|| headers.iter().position(|h| h.eq_ignore_ascii_case(wanted)))
            })
            .collect()
    };

    let cap = target_chunk_bytes.max(64 * 1024);
    let mut chunk_buf = Vec::with_capacity(cap + 8192);
    let mut chunk_rows = 0u64;
    let mut rec = csv::StringRecord::new();
    let mut cells: Vec<Option<String>> = Vec::with_capacity(col_indices.len());

    while rdr
        .read_record(&mut rec)
        .map_err(|e| format!("读取归档记录失败: {}", e))?
    {
        if cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        cells.clear();
        for idx_opt in &col_indices {
            match idx_opt.and_then(|idx| rec.get(idx)) {
                None => cells.push(None),
                Some(f) if f.is_empty() || f == r"\N" => cells.push(None),
                Some(f) => cells.push(Some(f.to_string())),
            }
        }
        write_pg_csv_row(&mut chunk_buf, &cells);
        chunk_rows += 1;

        if chunk_buf.len() >= cap {
            let out = std::mem::replace(&mut chunk_buf, Vec::with_capacity(cap + 8192));
            let n = chunk_rows;
            chunk_rows = 0;
            on_chunk(out, n)?;
        }
    }
    if !chunk_buf.is_empty() {
        on_chunk(chunk_buf, chunk_rows)?;
    }
    Ok(headers)
}
