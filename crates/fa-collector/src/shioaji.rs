//! Shioaji (SinoPac) adapter: consumes the official `rshioaji` local HTTP + SSE server
//! (`shioaji server start --production`, default http://127.0.0.1:8080) and writes
//! normalized events (fa_core::md) with the exchange timestamps Shioaji provides
//! (microseconds, Taipei time).
//!
//! Endpoints used (rshioaji skills/shioaji/references/HTTP_API.md, STREAMING.md):
//! * GET  /api/v1/data/contracts/{code}?security_type=FUT  -> target_code, delivery_month
//! * POST /api/v1/stream/subscribe {security_type, exchange, code, target_code, quote_type}
//! * GET  /api/v1/stream/data   (SSE; events tick_fop, bidask_fop, heartbeat)
//!
//! Read-only: this module never calls an order endpoint.

use anyhow::{bail, Context, Result};
use fa_core::md::{self, MdEvent, LV};
use serde_json::Value;
use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Shioaji futures code prefix -> our product code.
fn product_of(code: &str) -> Option<&'static str> {
    Some(match code.get(..3)? {
        "TXF" => "TX",
        "MXF" => "MTX",
        "TMF" => "TMF",
        "SPF" => "SPF",
        "UNF" => "UNF",
        "UDF" => "UDF",
        _ => return None,
    })
}

pub struct Resolved {
    /// code to subscribe with (alias such as TXFR1, or a real code)
    pub sub_code: String,
    pub target_code: Option<String>,
    /// code that appears in stream events
    pub stream_code: String,
    pub sym: String,
}

pub fn resolve_from_record(alias: &str, rec: &Value) -> Result<Resolved> {
    let target = rec["target_code"].as_str().filter(|s| !s.is_empty()).map(str::to_string);
    let real = target.clone().unwrap_or_else(|| rec["code"].as_str().unwrap_or(alias).to_string());
    let prod = product_of(&real).or_else(|| product_of(alias)).with_context(|| format!("unknown product for {alias}"))?;
    let dm = rec["delivery_month"].as_str().context("no delivery_month in contract record")?;
    // weekly contracts carry e.g. "202612W2"; keep the suffix so they never offset
    let sym = format!("{prod}{dm}");
    Ok(Resolved { sub_code: alias.to_string(), target_code: target, stream_code: real, sym })
}

fn price(v: &Value) -> f64 {
    match v {
        Value::String(s) => s.parse().unwrap_or(0.0),
        Value::Number(n) => n.as_f64().unwrap_or(0.0),
        _ => 0.0,
    }
}

fn ts_of(ev: &Value) -> Result<i64> {
    let date = ev["date"].as_str().context("date")?.replace('-', "");
    let time = ev["time"].as_str().context("time")?;
    md::taipei_to_ns(date.parse()?, time)
}

/// Parses one SSE `data:` payload into an event. Returns None for heartbeats, trial
/// matching (simtrade) and unknown codes.
pub fn parse_event(event: &str, data: &str, syms: &HashMap<String, String>, recv: i64) -> Result<Option<MdEvent>> {
    if event == "heartbeat" {
        return Ok(None);
    }
    let v: Value = serde_json::from_str(data).with_context(|| format!("bad json: {data}"))?;
    if v["simtrade"].as_bool().unwrap_or(false) {
        return Ok(None);
    }
    let code = v["code"].as_str().unwrap_or("");
    let Some(sym) = syms.get(code) else { return Ok(None) };
    let ts = ts_of(&v)?;
    match event {
        "tick_fop" => {
            let aggr = match v["tick_type"].as_i64() {
                Some(1) => 1,  // traded at the ask: buyer-initiated
                Some(2) => -1, // traded at the bid
                _ => 0,
            };
            Ok(Some(MdEvent::trade(ts, recv, "shioaji", sym, price(&v["close"]), v["volume"].as_i64().unwrap_or(0), aggr)))
        }
        "bidask_fop" => {
            let mut bid = [(0.0, 0i64); LV];
            let mut ask = [(0.0, 0i64); LV];
            for i in 0..LV {
                bid[i] = (price(&v["bid_price"][i]), v["bid_volume"][i].as_i64().unwrap_or(0));
                ask[i] = (price(&v["ask_price"][i]), v["ask_volume"][i].as_i64().unwrap_or(0));
            }
            Ok(Some(MdEvent::book(ts, recv, "shioaji", sym, bid, ask)))
        }
        _ => Ok(None),
    }
}

/// Session file for an event: night session (15:00-05:00) is filed under the date it started.
fn file_for(out: &Path, ts: i64) -> PathBuf {
    let sod = md::taipei_sod(ts);
    let day_secs = (ts.div_euclid(1_000_000_000) + 8 * 3600).div_euclid(86_400);
    let (tag, d) = if (8 * 3600 + 30 * 60..14 * 3600 + 30 * 60).contains(&sod) {
        ("day", day_secs)
    } else if sod < 8 * 3600 + 30 * 60 {
        ("night", day_secs - 1)
    } else {
        ("night", day_secs)
    };
    let date = chrono::DateTime::from_timestamp(d * 86_400, 0).unwrap().format("%Y%m%d").to_string();
    out.join(date).join(format!("{tag}.csv"))
}

struct Sink {
    out: PathBuf,
    cur: Option<(PathBuf, BufWriter<fs::File>)>,
    n: u64,
}

impl Sink {
    fn write(&mut self, e: &MdEvent) -> Result<()> {
        let p = file_for(&self.out, e.ts_exch);
        if self.cur.as_ref().map_or(true, |(c, _)| *c != p) {
            fs::create_dir_all(p.parent().unwrap())?;
            let new = !p.exists();
            let mut w = BufWriter::new(OpenOptions::new().create(true).append(true).open(&p)?);
            if new {
                writeln!(w, "{}", md::HEADER)?;
            }
            self.cur = Some((p, w));
        }
        let w = &mut self.cur.as_mut().unwrap().1;
        e.write_csv(w)?;
        self.n += 1;
        if self.n % 200 == 0 {
            w.flush()?;
        }
        Ok(())
    }
    fn flush(&mut self) {
        if let Some((_, w)) = self.cur.as_mut() {
            let _ = w.flush();
        }
    }
}

async fn resolve_all(client: &reqwest::Client, base: &str, codes: &[String]) -> Result<Vec<Resolved>> {
    let mut out = Vec::new();
    for c in codes {
        let url = format!("{base}/api/v1/data/contracts/{c}?security_type=FUT");
        let rec: Value = client.get(&url).send().await?.error_for_status()?.json().await?;
        out.push(resolve_from_record(c, &rec)?);
    }
    Ok(out)
}

async fn subscribe(client: &reqwest::Client, base: &str, r: &Resolved) -> Result<()> {
    for qt in ["Tick", "BidAsk"] {
        let body = serde_json::json!({
            "security_type": "FUT", "exchange": "TAIFEX", "code": r.sub_code,
            "target_code": r.target_code, "quote_type": qt
        });
        let v: Value = client.post(format!("{base}/api/v1/stream/subscribe")).json(&body).send().await?.json().await?;
        if !v["success"].as_bool().unwrap_or(false) {
            bail!("subscribe {} {qt} failed: {v}", r.sub_code);
        }
    }
    Ok(())
}

/// Runs until `minutes` elapse (0 = forever). Reconnects, re-resolves contracts every
/// 10 minutes (handles the monthly roll of R1/R2 aliases) and resubscribes.
pub async fn run(base: String, codes: Vec<String>, out: PathBuf, minutes: u64) -> Result<()> {
    let client = reqwest::Client::builder().connect_timeout(Duration::from_secs(10)).build()?;
    let started = std::time::Instant::now();
    let mut sink = Sink { out, cur: None, n: 0 };
    loop {
        if minutes > 0 && started.elapsed() > Duration::from_secs(minutes * 60) {
            sink.flush();
            return Ok(());
        }
        let res = async {
            let resolved = resolve_all(&client, &base, &codes).await?;
            for r in &resolved {
                subscribe(&client, &base, r).await?;
            }
            let syms: HashMap<String, String> = resolved.iter().map(|r| (r.stream_code.clone(), r.sym.clone())).collect();
            eprintln!("[shioaji] subscribed {:?}", syms);
            let mut resp = client.get(format!("{base}/api/v1/stream/data")).header("Accept", "text/event-stream").send().await?.error_for_status()?;
            let t0 = std::time::Instant::now();
            let (mut buf, mut event) = (String::new(), String::from("message"));
            loop {
                // heartbeats every 30 s: no bytes for 90 s means a dead connection
                let chunk = tokio::time::timeout(Duration::from_secs(90), resp.chunk()).await.context("SSE silent for 90 s")??;
                let Some(chunk) = chunk else { bail!("SSE stream closed") };
                buf.push_str(&String::from_utf8_lossy(&chunk));
                while let Some(i) = buf.find('\n') {
                    let line = buf[..i].trim_end_matches('\r').to_string();
                    buf.drain(..=i);
                    if let Some(e) = line.strip_prefix("event:") {
                        event = e.trim().to_string();
                    } else if let Some(d) = line.strip_prefix("data:") {
                        let recv = chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0);
                        match parse_event(&event, d.trim(), &syms, recv) {
                            Ok(Some(e)) => sink.write(&e)?,
                            Ok(None) => {}
                            Err(err) => eprintln!("[shioaji] skip: {err:#}"),
                        }
                    } else if line.is_empty() {
                        event = "message".into();
                    }
                }
                if t0.elapsed() > Duration::from_secs(600) || (minutes > 0 && started.elapsed() > Duration::from_secs(minutes * 60)) {
                    return Ok::<(), anyhow::Error>(()); // periodic re-resolve / stop
                }
            }
        }
        .await;
        sink.flush();
        if let Err(e) = res {
            eprintln!("[shioaji] {e:#}; reconnecting in 5 s");
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // Payload shapes copied from the rshioaji / Shioaji documentation examples (schema test only).
    const TICK: &str = r#"{"code":"TXFF6","date":"2026-05-20","time":"18:54:43.871000","open":"40270","underlying_price":"40020.82","bid_side_total_vol":10,"ask_side_total_vol":12,"avg_price":"40461.608055","close":"40608","high":"40700","low":"40200","amount":"40608","total_amount":"557560959","volume":1,"total_volume":13780,"tick_type":1,"chg_type":2,"price_chg":"484","pct_chg":"1.206261","simtrade":false}"#;
    const BIDASK: &str = r#"{"code":"TXFF6","date":"2026-05-20","time":"19:24:38.512000","bid_total_vol":19,"ask_total_vol":20,"bid_price":["40613","40612","40611","40610","40609"],"bid_volume":[1,3,5,3,7],"diff_bid_vol":[-1,0,0,0,2],"ask_price":["40618","40619","40620","40621","40622"],"ask_volume":[6,2,4,2,6],"diff_ask_vol":[0,0,0,0,0],"first_derived_bid_price":"0","first_derived_ask_price":"40622","first_derived_bid_vol":0,"first_derived_ask_vol":1,"underlying_price":"40020.82","simtrade":false}"#;

    #[test]
    fn parses_documented_payloads() {
        let syms: HashMap<String, String> = [("TXFF6".to_string(), "TX202606".to_string())].into();
        let t = parse_event("tick_fop", TICK, &syms, 0).unwrap().unwrap();
        assert_eq!((t.sym.as_str(), t.px, t.qty, t.aggr), ("TX202606", 40608.0, 1, 1));
        assert_eq!(t.ts_exch % 1_000_000_000, 871_000_000);
        assert_eq!(md::taipei_sod(t.ts_exch), 18 * 3600 + 54 * 60 + 43);
        let b = parse_event("bidask_fop", BIDASK, &syms, 0).unwrap().unwrap();
        assert_eq!(b.bid[0], (40613.0, 1));
        assert_eq!(b.ask[4], (40622.0, 6));
        assert!(parse_event("heartbeat", "{}", &syms, 0).unwrap().is_none());
        let rec: Value = serde_json::from_str(r#"{"code":"TXFR1","target_code":"TXFF6","delivery_month":"202606"}"#).unwrap();
        let r = resolve_from_record("TXFR1", &rec).unwrap();
        assert_eq!((r.stream_code.as_str(), r.sym.as_str()), ("TXFF6", "TX202606"));
    }

    #[test]
    fn night_session_files() {
        let out = Path::new("x");
        let night_late = md::taipei_to_ns(20261202, "01:00:00").unwrap();
        assert_eq!(file_for(out, night_late), Path::new("x/20261201/night.csv"));
        let day = md::taipei_to_ns(20261202, "09:00:00").unwrap();
        assert_eq!(file_for(out, day), Path::new("x/20261202/day.csv"));
    }
}
