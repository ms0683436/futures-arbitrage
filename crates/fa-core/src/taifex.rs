//! Parser for TAIFEX "期貨每筆成交資料" daily archives (Daily_YYYY_MM_DD.zip).
//!
//! Columns: 成交日期, 商品代號, 到期月份(週別), 成交時間(HHMMSS), 成交價格, 成交數量(B+S),
//!          近月價格, 遠月價格, 開盤集合競價.
//! Limitations (documented in the report): timestamps have 1-second resolution, there is no
//! aggressor side and no bid/ask. Rows are grouped by product/expiry and keep exchange
//! sequence order inside each group, so cross-product ordering inside a second is unknown.

use crate::instrument::Product;
use std::io::Read;
use std::path::Path;

#[derive(Clone, Debug)]
pub struct Trade {
    /// Seconds since 1970-01-01 of the Taiwan *local* wall-clock time (naive, no tz shift).
    pub ts: i64,
    pub prod: Product,
    /// Contract month YYYYMM (near leg for spread orders).
    pub exp: u32,
    /// Far leg YYYYMM for exchange calendar-spread orders, 0 otherwise.
    pub exp2: u32,
    /// Weekly contract (e.g. 202612W1) — excluded from monthly analysis.
    pub weekly: bool,
    pub px: f64,
    /// Lots (raw file reports buy+sell quantity, we halve it).
    pub lots: u32,
    pub near_px: f64,
    pub far_px: f64,
    pub auction: bool,
}

impl Trade {
    pub fn is_outright_monthly(&self) -> bool {
        self.exp2 == 0 && !self.weekly
    }
}

/// Days since epoch for a proleptic Gregorian date (Howard Hinnant's algorithm).
pub fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

pub fn ymd_hms_to_ts(date: u32, time: u32) -> i64 {
    let (y, m, d) = ((date / 10000) as i64, ((date / 100) % 100) as i64, (date % 100) as i64);
    let (hh, mm, ss) = ((time / 10000) as i64, ((time / 100) % 100) as i64, (time % 100) as i64);
    days_from_civil(y, m, d) * 86_400 + hh * 3600 + mm * 60 + ss
}

/// Seconds-of-day of a local timestamp.
pub fn sod(ts: i64) -> i64 {
    ts.rem_euclid(86_400)
}

/// Day session 08:45–13:45, everything else is the night session (15:00–05:00).
pub fn is_day_session(ts: i64) -> bool {
    let s = sod(ts);
    (8 * 3600 + 45 * 60..=13 * 3600 + 45 * 60).contains(&s)
}

fn parse_exp(s: &str) -> Option<(u32, u32, bool)> {
    if let Some((a, b)) = s.split_once('/') {
        return Some((a.get(..6)?.parse().ok()?, b.get(..6)?.parse().ok()?, false));
    }
    let base: u32 = s.get(..6)?.parse().ok()?;
    Some((base, 0, s.len() > 6))
}

/// Parse one archive, keeping only `products`. Output is sorted by (ts, original order).
pub fn read_day(path: &Path, products: &[Product]) -> anyhow::Result<Vec<Trade>> {
    let f = std::fs::File::open(path)?;
    let mut z = zip::ZipArchive::new(f)?;
    let mut buf = Vec::new();
    z.by_index(0)?.read_to_end(&mut buf)?;
    let mut out = Vec::with_capacity(1 << 20);
    for line in buf.split(|&b| b == b'\n').skip(1) {
        let line = String::from_utf8_lossy(line);
        let mut it = line.split(',').map(str::trim);
        let (Some(date), Some(code), Some(exp), Some(time), Some(px), Some(qty)) =
            (it.next(), it.next(), it.next(), it.next(), it.next(), it.next())
        else {
            continue;
        };
        let Some(prod) = Product::from_code(code) else { continue };
        if !products.contains(&prod) {
            continue;
        }
        let near = it.next().unwrap_or("-");
        let far = it.next().unwrap_or("-");
        let auction = it.next().unwrap_or("") == "*";
        let Some((e1, e2, weekly)) = parse_exp(exp) else { continue };
        let (Ok(date), Ok(time), Ok(px), Ok(qty)) =
            (date.parse::<u32>(), time.parse::<u32>(), px.parse::<f64>(), qty.parse::<u32>())
        else {
            continue;
        };
        out.push(Trade {
            ts: ymd_hms_to_ts(date, time),
            prod,
            exp: e1,
            exp2: e2,
            weekly,
            px,
            lots: qty / 2,
            near_px: near.parse().unwrap_or(f64::NAN),
            far_px: far.parse().unwrap_or(f64::NAN),
            auction,
        });
    }
    out.sort_by_key(|t| t.ts); // stable: keeps exchange order within (product, expiry)
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exp_parsing() {
        assert_eq!(parse_exp("202612"), Some((202612, 0, false)));
        assert_eq!(parse_exp("202612W1"), Some((202612, 0, true)));
        assert_eq!(parse_exp("202612/202701"), Some((202612, 202701, false)));
    }

    #[test]
    fn timestamps() {
        assert_eq!(days_from_civil(1970, 1, 1), 0);
        assert_eq!(ymd_hms_to_ts(19700102, 10203), 86_400 + 3600 + 120 + 3);
        assert!(is_day_session(ymd_hms_to_ts(20261201, 84500)));
        assert!(!is_day_session(ymd_hms_to_ts(20261201, 150000)));
    }
}
