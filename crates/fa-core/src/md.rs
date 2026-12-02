//! Source-independent market-data events: the boundary between collectors and analysis.
//!
//! Every source (TAIFEX MIS polling, Shioaji, Fubon Neo, Databento) is converted into the
//! same CSV schema, so the simulator never knows where data came from and sources can be
//! swapped. One row per event:
//!
//! ```text
//! ts_exch,ts_recv,src,sym,kind,px,qty,aggr,bp1..bp5,bv1..bv5,ap1..ap5,av1..av5
//! ```
//! * `ts_exch`: exchange event time, ns since the Unix epoch (UTC). For polled sources
//!   with no exchange time (MIS) it is the receive time, and `src` says so.
//! * `ts_recv`: local receive time, ns since epoch (UTC).
//! * `sym`: canonical contract = product code + delivery month, e.g. `TX202612`,
//!   `TMF202612`, `MES202612`. The same-month check for 部位互抵 is a string comparison
//!   of the month suffix. Weekly contracts get a `W<n>` suffix and never offset.
//! * `kind`: `T` trade (px, qty, aggr = +1 buyer-initiated, -1 seller, 0 unknown) or
//!   `B` book (5 levels, price 0 / size 0 for empty levels).

use anyhow::{anyhow, bail, Context, Result};
use std::io::{BufRead, Write};
use std::path::Path;

pub const LV: usize = 5;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Trade,
    Book,
}

#[derive(Clone, Debug, PartialEq)]
pub struct MdEvent {
    pub ts_exch: i64,
    pub ts_recv: i64,
    pub src: String,
    pub sym: String,
    pub kind: Kind,
    pub px: f64,
    pub qty: i64,
    pub aggr: i8,
    pub bid: [(f64, i64); LV],
    pub ask: [(f64, i64); LV],
}

pub const HEADER: &str = "ts_exch,ts_recv,src,sym,kind,px,qty,aggr,bp1,bp2,bp3,bp4,bp5,bv1,bv2,bv3,bv4,bv5,ap1,ap2,ap3,ap4,ap5,av1,av2,av3,av4,av5";

impl MdEvent {
    pub fn trade(ts_exch: i64, ts_recv: i64, src: &str, sym: &str, px: f64, qty: i64, aggr: i8) -> Self {
        MdEvent { ts_exch, ts_recv, src: src.into(), sym: sym.into(), kind: Kind::Trade, px, qty, aggr, bid: [(0.0, 0); LV], ask: [(0.0, 0); LV] }
    }

    pub fn book(ts_exch: i64, ts_recv: i64, src: &str, sym: &str, bid: [(f64, i64); LV], ask: [(f64, i64); LV]) -> Self {
        MdEvent { ts_exch, ts_recv, src: src.into(), sym: sym.into(), kind: Kind::Book, px: 0.0, qty: 0, aggr: 0, bid, ask }
    }

    pub fn write_csv<W: Write>(&self, w: &mut W) -> std::io::Result<()> {
        let k = if self.kind == Kind::Trade { 'T' } else { 'B' };
        write!(w, "{},{},{},{},{},{},{},{}", self.ts_exch, self.ts_recv, self.src, self.sym, k, self.px, self.qty, self.aggr)?;
        for side in [&self.bid, &self.ask] {
            for (p, _) in side.iter() {
                write!(w, ",{p}")?;
            }
            for (_, s) in side.iter() {
                write!(w, ",{s}")?;
            }
        }
        writeln!(w)
    }

    pub fn parse_csv(line: &str) -> Result<Self> {
        let f: Vec<&str> = line.trim_end().split(',').collect();
        if f.len() != 28 {
            bail!("expected 28 fields, got {}", f.len());
        }
        let num = |i: usize| -> Result<f64> { f[i].parse::<f64>().with_context(|| format!("field {i}: {:?}", f[i])) };
        let int = |i: usize| -> Result<i64> { f[i].parse::<i64>().with_context(|| format!("field {i}: {:?}", f[i])) };
        let mut bid = [(0.0, 0); LV];
        let mut ask = [(0.0, 0); LV];
        for i in 0..LV {
            bid[i] = (num(8 + i)?, int(13 + i)?);
            ask[i] = (num(18 + i)?, int(23 + i)?);
        }
        let kind = match f[4] {
            "T" => Kind::Trade,
            "B" => Kind::Book,
            k => bail!("bad kind {k}"),
        };
        Ok(MdEvent {
            ts_exch: int(0)?,
            ts_recv: int(1)?,
            src: f[2].into(),
            sym: f[3].into(),
            kind,
            px: num(5)?,
            qty: int(6)?,
            aggr: int(7)? as i8,
            bid,
            ask,
        })
    }
}

/// Reads one or more event files and returns all events sorted by (ts_exch, file order).
pub fn read_files<P: AsRef<Path>>(paths: &[P]) -> Result<Vec<MdEvent>> {
    let mut out = Vec::new();
    for p in paths {
        let f = std::fs::File::open(p.as_ref()).with_context(|| format!("open {}", p.as_ref().display()))?;
        for (n, line) in std::io::BufReader::new(f).lines().enumerate() {
            let line = line?;
            if n == 0 && line.starts_with("ts_exch") {
                continue;
            }
            if line.is_empty() {
                continue;
            }
            out.push(MdEvent::parse_csv(&line).with_context(|| format!("{}:{}", p.as_ref().display(), n + 1))?);
        }
    }
    out.sort_by_key(|e| e.ts_exch); // stable: keeps source order for equal timestamps
    Ok(out)
}

/// Canonical contract symbol, e.g. ("TX", 202612) -> "TX202612".
pub fn canonical(product: &str, yyyymm: u32) -> String {
    format!("{product}{yyyymm}")
}

/// Splits a canonical symbol into (product, "YYYYMM[Wn]").
pub fn split_sym(sym: &str) -> Option<(&str, &str)> {
    let i = sym.find(|c: char| c.is_ascii_digit())?;
    Some((&sym[..i], &sym[i..]))
}

/// TAIFEX 部位互抵 requires the same delivery month, and weekly contracts never offset.
pub fn same_month_offsettable(a: &str, b: &str) -> bool {
    match (split_sym(a), split_sym(b)) {
        (Some((_, ma)), Some((_, mb))) => ma == mb && ma.len() == 6,
        _ => false,
    }
}

/// Taipei wall clock (UTC+8, no DST) -> ns since the Unix epoch.
/// `date` = YYYYMMDD, `time` = "HH:MM:SS[.ffffff]".
pub fn taipei_to_ns(date: u32, time: &str) -> Result<i64> {
    let (hms, frac) = time.split_once('.').unwrap_or((time, ""));
    let p: Vec<&str> = hms.split(':').collect();
    if p.len() != 3 {
        return Err(anyhow!("bad time {time}"));
    }
    let (h, m, s): (i64, i64, i64) = (p[0].parse()?, p[1].parse()?, p[2].parse()?);
    let mut ns = 0i64;
    if !frac.is_empty() {
        let digits: String = frac.chars().take(9).collect();
        ns = digits.parse::<i64>()? * 10i64.pow(9 - digits.len() as u32);
    }
    let (y, mo, d) = ((date / 10000) as i64, ((date / 100) % 100) as i64, (date % 100) as i64);
    let days = crate::taifex::days_from_civil(y, mo, d);
    Ok((days * 86_400 + h * 3600 + m * 60 + s - 8 * 3600) * 1_000_000_000 + ns)
}

/// Seconds of the Taipei day for a UTC-ns timestamp.
pub fn taipei_sod(ts_ns: i64) -> i64 {
    (ts_ns.div_euclid(1_000_000_000) + 8 * 3600).rem_euclid(86_400)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn csv_roundtrip() {
        let mut bid = [(0.0, 0); LV];
        let mut ask = [(0.0, 0); LV];
        for i in 0..LV {
            bid[i] = (41_000.0 - i as f64, 1 + i as i64);
            ask[i] = (41_002.0 + i as f64, 2 + i as i64);
        }
        let e = MdEvent::book(1, 2, "shioaji", "TX202612", bid, ask);
        let mut buf = Vec::new();
        e.write_csv(&mut buf).unwrap();
        let back = MdEvent::parse_csv(std::str::from_utf8(&buf).unwrap()).unwrap();
        assert_eq!(e, back);
        let t = MdEvent::trade(5, 6, "mis", "TMF202612", 41_001.0, 3, -1);
        let mut buf = Vec::new();
        t.write_csv(&mut buf).unwrap();
        assert_eq!(t, MdEvent::parse_csv(std::str::from_utf8(&buf).unwrap()).unwrap());
        assert_eq!(HEADER.split(',').count(), 28);
    }

    #[test]
    fn months_and_time() {
        assert!(same_month_offsettable("TX202612", "TMF202612"));
        assert!(!same_month_offsettable("TX202612", "TMF202701"));
        assert!(!same_month_offsettable("MTX202612W2", "TX202612"));
        // 2026-12-01 09:00:00.5 Taipei = 01:00:00.5 UTC
        let ns = taipei_to_ns(20261201, "09:00:00.500000").unwrap();
        assert_eq!(ns % 1_000_000_000, 500_000_000);
        assert_eq!(taipei_sod(ns), 9 * 3600);
        assert_eq!(ns / 1_000_000_000 % 86_400, 3600);
    }
}
