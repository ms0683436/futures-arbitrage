//! TAIFEX MIS symbol decoding, e.g. "TXFL6-M" = TX, Dec (L) 2026, night session (-M).

use crate::instrument::Product;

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
