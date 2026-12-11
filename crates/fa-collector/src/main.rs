//! fa-collector — market data collectors (read-only, no order routing).
//!
//! * `mis`          : polls TAIFEX MIS (public, no credentials) for 5-level books of
//!                    TX/MTX/TMF (near + next monthly) and TAIFEX-listed US index futures,
//!                    writing de-duplicated snapshots to `data/live/<trade_date>/mis_<session>.csv`.
//! * `taifex-ticks` : downloads every TAIFEX tick-by-tick trade file still published on the
//!                    "previous 30 trading days" page into `data/raw/taifex_ticks/` (idempotent).
//!                    Run it daily (cron) to accumulate history beyond the 30-day window.

mod databento;
mod shioaji;

use anyhow::{Context, Result};
use chrono::{DateTime, Duration as CDuration, FixedOffset, NaiveTime, Timelike, Utc};
use clap::{Parser, Subcommand};
use serde_json::Value;
use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::time::Duration;

const MIS_LIST: &str = "https://mis.taifex.com.tw/futures/api/getQuoteList";
const MIS_DETAIL: &str = "https://mis.taifex.com.tw/futures/api/getQuoteDetail";
const TICKS_PAGE: &str = "https://www.taifex.com.tw/cht/3/dlFutPrevious30DaysSalesData";

#[derive(Parser)]
#[command(about = "futures-arbitrage data collectors (research only, never places orders)")]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// Poll TAIFEX MIS 5-level books
    Mis {
        #[arg(long, default_value = "data/live")]
        out: PathBuf,
        #[arg(long, default_value_t = 500)]
        interval_ms: u64,
        /// Stop after this many minutes (0 = run forever)
        #[arg(long, default_value_t = 0)]
        minutes: u64,
    },
    /// Record Shioaji millisecond ticks + 5-level books via a local `rshioaji` server
    /// (`shioaji server start --production`). Writes normalized events (fa_core::md).
    Shioaji {
        #[arg(long, default_value = "http://127.0.0.1:8080")]
        base: String,
        /// Shioaji contract codes; R1 = front month, R2 = next month (resolved on the server)
        #[arg(long, default_value = "TXFR1,MXFR1,TMFR1")]
        codes: String,
        #[arg(long, default_value = "data/md/shioaji")]
        out: PathBuf,
        #[arg(long, default_value_t = 0)]
        minutes: u64,
    },
    /// Databento CME historical data: quote the cost (free) or download (capped by --max-usd)
    Databento {
        /// "cost" or "fetch"
        action: String,
        /// raw CME symbols, e.g. ESZ6,MESZ6,NQZ6,MNQZ6
        #[arg(long, default_value = "ESZ6,MESZ6,NQZ6,MNQZ6")]
        symbols: String,
        #[arg(long, default_value = "mbp-1")]
        schema: String,
        /// ISO 8601, UTC, e.g. 2026-11-24T14:30
        #[arg(long)]
        start: String,
        #[arg(long)]
        end: String,
        #[arg(long, default_value = "data/raw/databento")]
        out: PathBuf,
        #[arg(long, default_value_t = 20.0)]
        max_usd: f64,
    },
    /// Convert recorded MIS snapshot files to normalized events (sub-second timing unknown)
    MisToMd {
        #[arg(long, default_value = "data/live")]
        input: PathBuf,
        #[arg(long, default_value = "data/md/mis")]
        out: PathBuf,
    },
    /// Download TAIFEX 30-day tick archives
    TaifexTicks {
        #[arg(long, default_value = "data/raw/taifex_ticks")]
        out: PathBuf,
    },
}

/// Open a CSV file for appending, writing `header` when it is new or empty. A collector killed
/// mid-write leaves a partial last line, and the next run would glue its first row onto it,
/// so the file is first cut back to its last complete line.
pub(crate) fn open_csv(path: &std::path::Path, header: &str) -> Result<fs::File> {
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir)?;
    }
    if fs::metadata(path).map_or(false, |m| m.len() > 0) {
        trim_partial_line(path)?;
    }
    let empty = fs::metadata(path).map_or(true, |m| m.len() == 0);
    let mut f = OpenOptions::new().create(true).append(true).open(path)?;
    if empty {
        writeln!(f, "{header}")?;
    }
    Ok(f)
}

fn trim_partial_line(path: &std::path::Path) -> Result<()> {
    use std::io::{Read, Seek, SeekFrom};
    let mut f = OpenOptions::new().read(true).write(true).open(path)?;
    let len = f.metadata()?.len();
    let mut end = len;
    let mut buf = vec![0u8; 64 * 1024];
    while end > 0 {
        let start = end.saturating_sub(buf.len() as u64);
        let chunk = &mut buf[..(end - start) as usize];
        f.seek(SeekFrom::Start(start))?;
        f.read_exact(chunk)?;
        if let Some(i) = chunk.iter().rposition(|&b| b == b'\n') {
            let keep = start + i as u64 + 1;
            if keep < len {
                eprintln!("[csv] {}: dropped a partial last line ({} bytes)", path.display(), len - keep);
                f.set_len(keep)?;
            }
            return Ok(());
        }
        end = start;
    }
    f.set_len(0)?; // no complete line at all
    Ok(())
}

fn tw_now() -> DateTime<FixedOffset> {
    Utc::now().with_timezone(&FixedOffset::east_opt(8 * 3600).unwrap())
}

/// Returns (MIS MarketType, session tag, trade_date) or None when the market is closed.
/// Day session 08:45-13:45, night session 15:00-05:00 (belongs to the *next* trade date at
/// TAIFEX, but we label files by the calendar date the night session started).
fn session(now: DateTime<FixedOffset>) -> Option<(&'static str, &'static str, String)> {
    let t = now.time();
    let hm = |h, m| NaiveTime::from_hms_opt(h, m, 0).unwrap();
    let wd = now.date_naive().format("%u").to_string().parse::<u32>().unwrap(); // 1=Mon
    if t >= hm(8, 40) && t <= hm(13, 50) && wd <= 5 {
        return Some(("0", "day", now.format("%Y%m%d").to_string()));
    }
    if t >= hm(14, 55) && wd <= 5 {
        return Some(("1", "night", now.format("%Y%m%d").to_string()));
    }
    if t <= hm(5, 5) && (2..=6).contains(&wd) {
        let d = now - CDuration::hours(6);
        return Some(("1", "night", d.format("%Y%m%d").to_string()));
    }
    None
}

struct Product {
    kind: &'static str,
    cid: &'static str,
    max_contracts: usize,
    /// "F" = outright futures, "FS" = exchange calendar-spread order book
    symbol_type: &'static str,
}

const PRODUCTS: &[Product] = &[
    Product { kind: "1", cid: "TXF", max_contracts: 2, symbol_type: "F" },
    Product { kind: "1", cid: "MXF", max_contracts: 2, symbol_type: "F" },
    Product { kind: "1", cid: "TMF", max_contracts: 2, symbol_type: "F" },
    Product { kind: "3", cid: "SPF", max_contracts: 1, symbol_type: "F" },
    Product { kind: "3", cid: "UNF", max_contracts: 1, symbol_type: "F" },
    Product { kind: "3", cid: "UDF", max_contracts: 1, symbol_type: "F" },
    Product { kind: "3", cid: "SXF", max_contracts: 1, symbol_type: "F" },
    // front/next calendar spread books, e.g. "MXFL6/A7-M"
    Product { kind: "1", cid: "TXF", max_contracts: 1, symbol_type: "FS" },
    Product { kind: "1", cid: "MXF", max_contracts: 1, symbol_type: "FS" },
    Product { kind: "1", cid: "TMF", max_contracts: 1, symbol_type: "FS" },
];

async fn discover(client: &reqwest::Client, market: &str) -> Result<Vec<String>> {
    let mut out = Vec::new();
    for p in PRODUCTS {
        let body = serde_json::json!({
            "MarketType": market, "SymbolType": p.symbol_type, "KindID": p.kind, "CID": p.cid,
            "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"
        });
        let v: Value = tokio::time::timeout(Duration::from_secs(10), async {
            client.post(MIS_LIST).json(&body).send().await?.json::<Value>().await
        })
        .await
        .map_err(|_| anyhow::anyhow!("discover timed out"))??;
        let list = v["RtData"]["QuoteList"].as_array().cloned().unwrap_or_default();
        // Monthly contracts look like "TXFL6-M"; weekly MTX look like "MX1L6-M"; spot "TXF-P".
        let picked: Vec<String> = list
            .iter()
            .filter_map(|q| q["SymbolID"].as_str().map(str::to_string))
            .filter(|s| {
                if p.symbol_type == "FS" {
                    // "TXFL6/A7-M": first listed = front/next monthly spread
                    s.starts_with(p.cid) && s.len() == 10
                } else {
                    s.starts_with(p.cid) && s.len() == 7 && !s.ends_with("-S") && !s.ends_with("-P")
                }
            })
            .take(p.max_contracts)
            .collect();
        out.extend(picked);
    }
    Ok(out)
}

const FIELDS: &[&str] = &[
    "CDate", "CTime", "CLastPrice", "CSingleVolume", "CTotalVolume",
    "CBidPrice1", "CBidSize1", "CBidPrice2", "CBidSize2", "CBidPrice3", "CBidSize3",
    "CBidPrice4", "CBidSize4", "CBidPrice5", "CBidSize5",
    "CAskPrice1", "CAskSize1", "CAskPrice2", "CAskSize2", "CAskPrice3", "CAskSize3",
    "CAskPrice4", "CAskSize4", "CAskPrice5", "CAskSize5",
];

async fn run_mis(out: PathBuf, interval_ms: u64, minutes: u64) -> Result<()> {
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(10))
        .user_agent("futures-arbitrage-research/0.1")
        .build()?;
    let started = std::time::Instant::now();
    let mut symbols: Vec<String> = Vec::new();
    let mut last_discover: Option<std::time::Instant> = None;
    let mut last_key: HashMap<String, String> = HashMap::new();
    let mut cur_session = String::new();
    let mut n_rows: u64 = 0;
    let mut n_err: u64 = 0;
    loop {
        if minutes > 0 && started.elapsed() > Duration::from_secs(minutes * 60) {
            eprintln!("[mis] time limit reached, rows={n_rows} errors={n_err}");
            return Ok(());
        }
        let now = tw_now();
        let Some((market, tag, tdate)) = session(now) else {
            tokio::time::sleep(Duration::from_secs(30)).await;
            continue;
        };
        let sess_key = format!("{tdate}_{tag}");
        if sess_key != cur_session
            || last_discover.map_or(true, |t| t.elapsed() > Duration::from_secs(600))
        {
            match discover(&client, market).await {
                Ok(s) if !s.is_empty() => {
                    if s != symbols {
                        eprintln!("[mis] {} {sess_key} symbols={s:?}", now.format("%H:%M:%S"));
                    }
                    symbols = s;
                    cur_session = sess_key.clone();
                    last_discover = Some(std::time::Instant::now());
                }
                Ok(_) => {}
                Err(e) => {
                    n_err += 1;
                    eprintln!("[mis] discover error: {e:#}");
                    tokio::time::sleep(Duration::from_secs(5)).await;
                    continue;
                }
            }
        }
        let tick_start = std::time::Instant::now();
        let sent_ns = Utc::now().timestamp_nanos_opt().unwrap_or(0);
        let body = serde_json::json!({ "SymbolID": symbols });
        // hard overall deadline: a stalled connection must never freeze the collector
        let resp = match tokio::time::timeout(
            Duration::from_secs(8),
            async { client.post(MIS_DETAIL).json(&body).send().await?.json::<Value>().await },
        )
        .await
        {
            Ok(r) => r.map_err(anyhow::Error::from),
            Err(_) => Err(anyhow::anyhow!("poll timed out")),
        };
        let recv_ns = Utc::now().timestamp_nanos_opt().unwrap_or(0);
        // Heartbeat: one line per poll (ok or not) so the analysis can tell "book unchanged"
        // from "no data" and measure request round-trip (an upper bound on quote staleness
        // added by the transport; MIS's own publication cadence is ~0.5-0.7 s on top).
        {
            let path = out.join(&tdate).join(format!("polls_{tag}.csv"));
            let mut f = open_csv(&path, "sent_ns,recv_ns,ok,n_quotes")?;
            let n = resp.as_ref().ok().and_then(|v| v["RtData"]["QuoteList"].as_array().map(|a| a.len())).unwrap_or(0);
            writeln!(f, "{sent_ns},{recv_ns},{},{n}", resp.is_ok() as u8)?;
        }
        match resp {
            Ok(v) => {
                let dir = out.join(&tdate);
                let path = dir.join(format!("mis_{tag}.csv"));
                let mut f = open_csv(&path, &format!("recv_ns,symbol,{}", FIELDS.join(",")))?;
                for q in v["RtData"]["QuoteList"].as_array().into_iter().flatten() {
                    let sym = q["SymbolID"].as_str().unwrap_or("").to_string();
                    let vals: Vec<String> = FIELDS
                        .iter()
                        .map(|k| q[*k].as_str().unwrap_or("").to_string())
                        .collect();
                    let key = vals[1..].join(",");
                    if last_key.get(&sym) == Some(&key) {
                        continue;
                    }
                    writeln!(f, "{recv_ns},{sym},{}", vals.join(","))?;
                    last_key.insert(sym, key);
                    n_rows += 1;
                }
            }
            Err(e) => {
                n_err += 1;
                eprintln!("[mis] poll error: {e:#}");
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        }
        if now.second() == 0 && now.minute() % 15 == 0 {
            eprintln!("[mis] {} rows={n_rows} errors={n_err}", now.format("%H:%M:%S"));
        }
        let el = tick_start.elapsed();
        if el < Duration::from_millis(interval_ms) {
            tokio::time::sleep(Duration::from_millis(interval_ms) - el).await;
        }
    }
}

async fn run_ticks(out: PathBuf) -> Result<()> {
    fs::create_dir_all(&out)?;
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(120))
        .user_agent("futures-arbitrage-research/0.1")
        .build()?;
    let html = client.get(TICKS_PAGE).send().await?.text().await?;
    let mut urls: Vec<String> = html
        .split('\'')
        .flat_map(|s| s.split('"'))
        .filter(|s| s.contains("/DailydownloadCSV/Daily_") && s.ends_with(".zip"))
        .map(|s| s.to_string())
        .collect();
    urls.sort();
    urls.dedup();
    eprintln!("[ticks] {} archives listed", urls.len());
    // TAIFEX publishes the newest archive in stages (the night part first, the day session
    // after the close), so the two most recent files are always fetched again.
    let n = urls.len();
    for (i, u) in urls.into_iter().enumerate() {
        let name = u.rsplit('/').next().unwrap().to_string();
        let dest = out.join(&name);
        if i + 2 < n && dest.exists() && fs::metadata(&dest)?.len() > 0 {
            continue;
        }
        let bytes = client.get(&u).send().await?.error_for_status()?.bytes().await
            .with_context(|| format!("download {u}"))?;
        // Validate it is a zip before persisting.
        zip::ZipArchive::new(std::io::Cursor::new(bytes.as_ref()))
            .with_context(|| format!("bad zip {name}"))?;
        fs::write(&dest, &bytes)?;
        eprintln!("[ticks] saved {name} ({} KB)", bytes.len() / 1024);
    }
    Ok(())
}

fn mis_to_md(input: &std::path::Path, out: &std::path::Path) -> Result<()> {
    for day in fs::read_dir(input)? {
        let day = day?.path();
        for f in fs::read_dir(&day)? {
            let f = f?.path();
            let name = f.file_name().unwrap().to_string_lossy().to_string();
            let Some(tag) = name.strip_prefix("mis_").and_then(|n| n.strip_suffix(".csv")) else { continue };
            let ev = fa_core::mis::file_to_md(&f, 2020)?;
            let dest = out.join(day.file_name().unwrap()).join(format!("{tag}.csv"));
            fs::create_dir_all(dest.parent().unwrap())?;
            let mut w = std::io::BufWriter::new(fs::File::create(&dest)?);
            writeln!(w, "{}", fa_core::md::HEADER)?;
            for e in &ev {
                e.write_csv(&mut w)?;
            }
            eprintln!("[mis-to-md] {} -> {} ({} events)", f.display(), dest.display(), ev.len());
        }
    }
    Ok(())
}

#[tokio::main]
async fn main() -> Result<()> {
    match Cli::parse().cmd {
        Cmd::Mis { out, interval_ms, minutes } => run_mis(out, interval_ms, minutes).await,
        Cmd::TaifexTicks { out } => run_ticks(out).await,
        Cmd::Shioaji { base, codes, out, minutes } => {
            shioaji::run(base, codes.split(',').map(str::to_string).collect(), out, minutes).await
        }
        Cmd::MisToMd { input, out } => mis_to_md(&input, &out),
        Cmd::Databento { action, symbols, schema, start, end, out, max_usd } => match action.as_str() {
            "cost" => {
                let mut total = 0.0;
                for s in symbols.split(',') {
                    let c = databento::cost(s, &schema, &start, &end).await?;
                    println!("{s}\t{schema}\t{start}..{end}\tUSD {c:.2}");
                    total += c;
                }
                println!("total\tUSD {total:.2}");
                Ok(())
            }
            "fetch" => {
                for s in symbols.split(',') {
                    databento::fetch(s, &schema, &start, &end, &out, max_usd).await?;
                }
                Ok(())
            }
            a => anyhow::bail!("unknown action {a} (cost|fetch)"),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn open_csv_drops_partial_last_line() {
        let dir = std::env::temp_dir().join(format!("fa_open_csv_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let p = dir.join("a.csv");
        writeln!(open_csv(&p, "h1,h2").unwrap(), "1,2").unwrap();
        // a killed writer left half a row
        OpenOptions::new().append(true).open(&p).unwrap().write_all(b"3,").unwrap();
        writeln!(open_csv(&p, "h1,h2").unwrap(), "5,6").unwrap();
        assert_eq!(fs::read_to_string(&p).unwrap(), "h1,h2\n1,2\n5,6\n");
        // nothing but a partial header: start over with the header
        let q = dir.join("b.csv");
        fs::write(&q, "h1,").unwrap();
        writeln!(open_csv(&q, "h1,h2").unwrap(), "7,8").unwrap();
        assert_eq!(fs::read_to_string(&q).unwrap(), "h1,h2\n7,8\n");
        let _ = fs::remove_dir_all(&dir);
    }
}
