//! TAIFEX MIS symbol decoding, e.g. "TXFL6-M" = TX, Dec (L) 2026, night session (-M).

use crate::instrument::Product;
use crate::md::{canonical, MdEvent, LV};
use anyhow::{Context, Result};
use std::collections::HashMap;
use std::io::BufRead;

/// Returns (product, YYYYMM, is_night).
pub fn decode_symbol(sym: &str, decade_base: u32) -> Option<(Product, u32, bool)> {
    let (body, sess) = sym.split_once('-')?;
    if body.len() != 5 {
        return None;
    }
    let prod = Product::from_mis_prefix(&body[..3])?;
    let month = (body.as_bytes()[3] as char).to_ascii_uppercase() as u32;
    if !(('A' as u32)..=('L' as u32)).contains(&month) {
        return None;
    }
    let m = month - 'A' as u32 + 1;
    let y_digit: u32 = body[4..5].parse().ok()?;
    // Caller passes the decade (e.g. 2020); contracts never span a decade boundary in our data.
    let year = decade_base + y_digit;
    Some((prod, year * 100 + m, sess == "M"))
}

/// Converts a collector file `mis_<session>.csv` into normalized events. MIS has no
/// exchange timestamp below one second, so `ts_exch` = receive time and `src` = "mis".
/// Spread-order books ("TXFL6/A7-M") are skipped. A trade event is emitted when the
/// cumulative volume of a contract increases (qty = increase, price = last, aggressor unknown).
pub fn file_to_md(path: &std::path::Path, decade_base: u32) -> Result<Vec<MdEvent>> {
    let f = std::fs::File::open(path).with_context(|| format!("open {}", path.display()))?;
    let mut lines = std::io::BufReader::new(f).lines();
    let header = lines.next().context("empty file")??;
    let col: HashMap<&str, usize> = header.split(',').enumerate().map(|(i, c)| (c, i)).collect();
    let idx = |name: &str| col.get(name).copied().with_context(|| format!("missing column {name}"));
    let (i_recv, i_sym, i_last, i_tot) = (idx("recv_ns")?, idx("symbol")?, idx("CLastPrice")?, idx("CTotalVolume")?);
    let mut lvl = Vec::new();
    for k in 1..=LV {
        lvl.push((idx(&format!("CBidPrice{k}"))?, idx(&format!("CBidSize{k}"))?, idx(&format!("CAskPrice{k}"))?, idx(&format!("CAskSize{k}"))?));
    }
    let mut last_vol: HashMap<String, i64> = HashMap::new();
    let mut out = Vec::new();
    for line in lines {
        let line = line?;
        let f: Vec<&str> = line.split(',').collect();
        if f.len() < header.split(',').count() {
            continue;
        }
        let Some((prod, ym, _night)) = decode_symbol(f[i_sym], decade_base) else { continue };
        let sym = canonical(prod.code(), ym);
        let ts: i64 = f[i_recv].parse().unwrap_or(0);
        let num = |s: &str| s.parse::<f64>().unwrap_or(0.0);
        let mut bid = [(0.0, 0i64); LV];
        let mut ask = [(0.0, 0i64); LV];
        for (k, &(bp, bs, ap, asz)) in lvl.iter().enumerate() {
            bid[k] = (num(f[bp]), num(f[bs]) as i64);
            ask[k] = (num(f[ap]), num(f[asz]) as i64);
        }
        if let Ok(tot) = f[i_tot].parse::<i64>() {
            let prev = last_vol.insert(sym.clone(), tot);
            if let Some(p) = prev {
                if tot > p {
                    out.push(MdEvent::trade(ts, ts, "mis", &sym, num(f[i_last]), tot - p, 0));
                }
            }
        }
        out.push(MdEvent::book(ts, ts, "mis", &sym, bid, ask));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decode() {
        assert_eq!(decode_symbol("TXFL6-M", 2020), Some((Product::TX, 202612, true)));
        assert_eq!(decode_symbol("MXFA7-F", 2020), Some((Product::MTX, 202701, false)));
        assert_eq!(decode_symbol("TXF-S", 2020), None);
    }
}
