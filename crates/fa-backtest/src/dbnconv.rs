//! Databento DBN (CME MBP-1) -> normalized events (fa_core::md).
//!
//! One file per raw symbol (as written by `fa-collector databento fetch`, file name
//! `<SYMBOL>_<schema>_...dbn[.zst]`). A book event is emitted only when the top of book
//! (price or size on either side) changes, and a trade event for every `T` action (side B =
//! buyer-initiated, A = seller-initiated). `ts_exch` = matching-engine time (ts_event),
//! `ts_recv` = Databento capture time.

use anyhow::{bail, Context, Result};
use dbn::decode::{DbnDecoder, DecodeRecord};
use dbn::{Mbp1Msg, UNDEF_PRICE};
use fa_core::md::{MdEvent, LV};
use std::path::Path;

/// CME raw symbol (e.g. ESZ6, MNQH7) -> canonical (ES202612, MNQ202703).
/// `decade_base` resolves the single year digit (2020 -> 202x).
pub fn cme_canonical(raw: &str, decade_base: u32) -> Option<String> {
    let codes = "FGHJKMNQUVXZ";
    let n = raw.len();
    if n < 3 {
        return None;
    }
    let (root, mon, yr) = (&raw[..n - 2], raw.as_bytes()[n - 2] as char, raw.as_bytes()[n - 1] as char);
    let m = codes.find(mon)? as u32 + 1;
    let y = decade_base + yr.to_digit(10)?;
    Some(format!("{root}{}", y * 100 + m))
}

fn px(p: i64) -> f64 {
    if p == UNDEF_PRICE { 0.0 } else { p as f64 / 1e9 }
}

fn convert<D: DecodeRecord>(mut dec: D, sym: &str) -> Result<Vec<MdEvent>> {
    let mut out = Vec::new();
    let mut last: Option<(f64, u32, f64, u32)> = None;
    while let Some(r) = dec.decode_record::<Mbp1Msg>()? {
        let (te, tr) = (r.hd.ts_event as i64, r.ts_recv as i64);
        if r.action as u8 == b'T' {
            let aggr = match r.side as u8 {
                b'B' => 1,
                b'A' => -1,
                _ => 0,
            };
            out.push(MdEvent::trade(te, tr, "databento", sym, px(r.price), r.size as i64, aggr));
        }
        let l = &r.levels[0];
        let top = (px(l.bid_px), l.bid_sz, px(l.ask_px), l.ask_sz);
        if last != Some(top) {
            last = Some(top);
            let mut bid = [(0.0, 0i64); LV];
            let mut ask = [(0.0, 0i64); LV];
            bid[0] = (top.0, top.1 as i64);
            ask[0] = (top.2, top.3 as i64);
            out.push(MdEvent::book(te, tr, "databento", sym, bid, ask));
        }
    }
    Ok(out)
}

pub fn file_to_md(path: &Path) -> Result<Vec<MdEvent>> {
    let name = path.file_name().and_then(|n| n.to_str()).context("file name")?;
    let raw = name.split('_').next().unwrap_or("");
    let Some(sym) = cme_canonical(raw, 2020) else { bail!("cannot parse CME symbol from {name}") };
    if name.ends_with(".zst") {
        convert(DbnDecoder::from_zstd_file(path)?, &sym)
    } else {
        convert(DbnDecoder::from_file(path)?, &sym)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use dbn::encode::{DbnEncoder, EncodeRecord};
    use dbn::{BidAskPair, MetadataBuilder, SType, Schema};

    #[test]
    fn symbols() {
        assert_eq!(cme_canonical("ESZ6", 2020).as_deref(), Some("ES202612"));
        assert_eq!(cme_canonical("MNQH7", 2020).as_deref(), Some("MNQ202703"));
        assert_eq!(cme_canonical("ES", 2020), None);
    }

    /// Format test with two hand-written records (not market data): the decoder path,
    /// fixed-point prices and top-of-book de-duplication work.
    #[test]
    fn decodes_mbp1() {
        let dir = std::env::temp_dir().join(format!("fa_dbn_test_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("ESZ6_mbp-1_test.dbn");
        let meta = MetadataBuilder::new()
            .dataset("GLBX.MDP3".to_string())
            .schema(Some(Schema::Mbp1))
            .start(0)
            .stype_in(Some(SType::RawSymbol))
            .stype_out(SType::InstrumentId)
            .build();
        let mut rec = Mbp1Msg::default();
        rec.hd.ts_event = 1_000;
        rec.ts_recv = 1_010;
        rec.action = b'A' as _;
        rec.levels[0] = BidAskPair { bid_px: 6_000_250_000_000, ask_px: 6_000_500_000_000, bid_sz: 10, ask_sz: 12, bid_ct: 1, ask_ct: 1 };
        let mut trade = rec.clone();
        trade.hd.ts_event = 2_000;
        trade.action = b'T' as _;
        trade.side = b'B' as _;
        trade.price = 6_000_500_000_000;
        trade.size = 2;
        {
            let f = std::fs::File::create(&path).unwrap();
            let mut enc = DbnEncoder::new(f, &meta).unwrap();
            enc.encode_record(&rec).unwrap();
            enc.encode_record(&trade).unwrap(); // same top of book: no second book event
        }
        let ev = file_to_md(&path).unwrap();
        assert_eq!(ev.len(), 2);
        assert_eq!(ev[0].sym, "ES202612");
        assert_eq!(ev[0].bid[0], (6000.25, 10));
        assert_eq!((ev[1].px, ev[1].qty, ev[1].aggr), (6000.5, 2, 1));
        std::fs::remove_dir_all(&dir).ok();
    }
}
