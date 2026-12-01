//! Loads TAIFEX tick archives into per-day, per-leg trade vectors.

use fa_core::taifex::{read_day, Trade};
use fa_core::Product;
use rayon::prelude::*;
use std::collections::{BTreeSet, HashMap};
use std::path::{Path, PathBuf};

/// Leg selector: 0 = front monthly contract, 1 = next monthly contract.
pub type LegKey = (Product, u8);

#[derive(Clone, Copy, Debug)]
pub struct LegTrade {
    pub ts: i64,
    pub px: f64,
    pub lots: u32,
}

pub struct Day {
    /// Trade date as in the file name (YYYYMMDD); includes the preceding night session.
    pub date: u32,
    pub legs: HashMap<LegKey, Vec<LegTrade>>,
    /// (front, next) contract months per product.
    pub exps: HashMap<Product, (u32, u32)>,
    /// Products whose front contract expires (final settlement) on this trade date.
    pub front_expires: Vec<Product>,
    /// Exchange calendar-spread order trades (kept for analysis).
    pub spread_trades: Vec<Trade>,
    /// Local ts of 00:00 of `date`.
    pub midnight: i64,
}

impl Day {
    pub fn leg(&self, k: LegKey) -> &[LegTrade] {
        self.legs.get(&k).map(|v| v.as_slice()).unwrap_or(&[])
    }
}

pub fn list_files(dir: &Path) -> Vec<PathBuf> {
    let mut v: Vec<PathBuf> = std::fs::read_dir(dir)
        .map(|it| it.filter_map(|e| e.ok().map(|e| e.path())).collect())
        .unwrap_or_default();
    v.retain(|p| p.extension().is_some_and(|e| e == "zip"));
    v.sort();
    v
}

pub fn load(dir: &Path, products: &[Product]) -> anyhow::Result<Vec<Day>> {
    let files = list_files(dir);
    let parsed: Vec<(u32, Vec<Trade>)> = files
        .par_iter()
        .map(|f| {
            let stem = f.file_stem().unwrap().to_string_lossy().replace("Daily_", "").replace('_', "");
            let date: u32 = stem.parse().expect("file date");
            let trades = read_day(f, products).expect("parse");
            (date, trades)
        })
        .collect();

    // monthly expiries present per (date, product)
    let exp_sets: Vec<HashMap<Product, BTreeSet<u32>>> = parsed
        .iter()
        .map(|(_, tr)| {
            let mut m: HashMap<Product, BTreeSet<u32>> = HashMap::new();
            for t in tr.iter().filter(|t| t.is_outright_monthly()) {
                m.entry(t.prod).or_default().insert(t.exp);
            }
            m
        })
        .collect();

    let mut days = Vec::with_capacity(parsed.len());
    for (i, (date, trades)) in parsed.into_iter().enumerate() {
        let mut exps = HashMap::new();
        let mut front_expires = Vec::new();
        for (&p, set) in &exp_sets[i] {
            let mut it = set.iter();
            let front = *it.next().unwrap();
            let next = it.next().copied().unwrap_or(0);
            exps.insert(p, (front, next));
            // expires today if the contract is absent from the next trading day's file
            if let Some(nxt) = exp_sets.get(i + 1) {
                if !nxt.get(&p).is_some_and(|s| s.contains(&front)) {
                    front_expires.push(p);
                }
            }
        }
        let mut legs: HashMap<LegKey, Vec<LegTrade>> = HashMap::new();
        let mut spread_trades = Vec::new();
        for t in trades {
            if t.exp2 != 0 {
                spread_trades.push(t);
                continue;
            }
            if t.weekly || t.auction {
                continue;
            }
            let Some(&(f, n)) = exps.get(&t.prod) else { continue };
            let leg = if t.exp == f {
                0
            } else if t.exp == n {
                1
            } else {
                continue;
            };
            legs.entry((t.prod, leg)).or_default().push(LegTrade { ts: t.ts, px: t.px, lots: t.lots });
        }
        let midnight = fa_core::taifex::ymd_hms_to_ts(date, 0);
        days.push(Day { date, legs, exps, front_expires, spread_trades, midnight });
    }
    Ok(days)
}
