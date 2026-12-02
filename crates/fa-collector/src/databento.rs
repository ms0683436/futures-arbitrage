//! Databento historical API (CME Globex MDP 3.0, dataset GLBX.MDP3) over plain HTTPS.
//!
//! * `cost`: `metadata.get_cost` for a request. It is free and must always run before a
//!   download.
//! * `fetch`: `timeseries.get_range` streamed to a zstd-compressed DBN file. It refuses to
//!   download when the quoted cost exceeds `--max-usd`.
//!
//! Authentication is HTTP Basic with the API key as user name and an empty password.
//! The key is read from DATABENTO_API_KEY. In a managed environment where the proxy injects
//! the credential, a placeholder is sent and the proxy replaces it.

use anyhow::{bail, Context, Result};
use std::io::Write;
use std::path::Path;
use std::time::Duration;

const BASE: &str = "https://hist.databento.com/v0";

fn client() -> Result<reqwest::Client> {
    Ok(reqwest::Client::builder().connect_timeout(Duration::from_secs(20)).timeout(Duration::from_secs(3600)).build()?)
}

fn key() -> String {
    std::env::var("DATABENTO_API_KEY").unwrap_or_else(|_| "db-placeholder-injected-by-proxy".into())
}

fn params<'a>(symbols: &'a str, schema: &'a str, start: &'a str, end: &'a str) -> Vec<(&'static str, &'a str)> {
    vec![("dataset", "GLBX.MDP3"), ("symbols", symbols), ("schema", schema), ("start", start), ("end", end), ("stype_in", "raw_symbol")]
}

pub async fn cost(symbols: &str, schema: &str, start: &str, end: &str) -> Result<f64> {
    let resp = client()?.get(format!("{BASE}/metadata.get_cost")).basic_auth(key(), Some("")).query(&params(symbols, schema, start, end)).send().await?;
    let status = resp.status();
    let body = resp.text().await?;
    if !status.is_success() {
        bail!("get_cost {status}: {body}");
    }
    body.trim().parse::<f64>().with_context(|| format!("unexpected get_cost response: {body}"))
}

pub async fn fetch(symbol: &str, schema: &str, start: &str, end: &str, out_dir: &Path, max_usd: f64) -> Result<()> {
    let usd = cost(symbol, schema, start, end).await?;
    eprintln!("[databento] {symbol} {schema} {start}..{end}: quoted USD {usd:.2}");
    if usd > max_usd {
        bail!("quoted cost USD {usd:.2} exceeds --max-usd {max_usd}");
    }
    std::fs::create_dir_all(out_dir)?;
    let dest = out_dir.join(format!("{symbol}_{schema}_{start}_{end}.dbn.zst").replace(':', ""));
    if dest.exists() {
        eprintln!("[databento] {} exists, skipping", dest.display());
        return Ok(());
    }
    let mut form = params(symbol, schema, start, end);
    form.push(("encoding", "dbn"));
    form.push(("compression", "zstd"));
    let mut resp = client()?.post(format!("{BASE}/timeseries.get_range")).basic_auth(key(), Some("")).form(&form).send().await?;
    if !resp.status().is_success() {
        let s = resp.status();
        bail!("get_range {s}: {}", resp.text().await.unwrap_or_default());
    }
    let tmp = dest.with_extension("part");
    let mut f = std::io::BufWriter::new(std::fs::File::create(&tmp)?);
    let mut n = 0usize;
    while let Some(chunk) = resp.chunk().await? {
        f.write_all(&chunk)?;
        n += chunk.len();
    }
    f.flush()?;
    std::fs::rename(&tmp, &dest)?;
    eprintln!("[databento] saved {} ({:.1} MB compressed)", dest.display(), n as f64 / 1e6);
    Ok(())
}
