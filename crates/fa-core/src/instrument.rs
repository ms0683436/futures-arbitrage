use serde::{Deserialize, Serialize};

/// Products the research covers. Multipliers/fees are TAIFEX official values (Dec 2026):
/// * multipliers: TX 200, MTX 50, TMF 10 NTD/pt; SPF 200 NTD/pt (TAIFEX contract specs)
/// * exchange fee floor per side = 交易經手費 + 結算手續費 (feeSchedules page)
/// * original margin (indexMarging page, fetched 2026-12-01)
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub enum Product {
    TX,
    MTX,
    TMF,
    SPF,
    UNF,
    UDF,
    SXF,
}

impl Product {
    pub const ALL: [Product; 7] = [
        Product::TX,
        Product::MTX,
        Product::TMF,
        Product::SPF,
        Product::UNF,
        Product::UDF,
        Product::SXF,
    ];

    pub fn from_code(s: &str) -> Option<Self> {
        Some(match s {
            "TX" => Product::TX,
            "MTX" => Product::MTX,
            "TMF" => Product::TMF,
            "SPF" => Product::SPF,
            "UNF" => Product::UNF,
            "UDF" => Product::UDF,
            "SXF" => Product::SXF,
            _ => return None,
        })
    }

    /// TAIFEX MIS symbol prefix (e.g. "TXFL6-M" -> TX).
    pub fn from_mis_prefix(s: &str) -> Option<Self> {
        Some(match s {
            "TXF" => Product::TX,
            "MXF" => Product::MTX,
            "TMF" => Product::TMF,
            "SPF" => Product::SPF,
            "UNF" => Product::UNF,
            "UDF" => Product::UDF,
            "SXF" => Product::SXF,
            _ => return None,
        })
    }

    pub fn code(self) -> &'static str {
        match self {
            Product::TX => "TX",
            Product::MTX => "MTX",
            Product::TMF => "TMF",
            Product::SPF => "SPF",
            Product::UNF => "UNF",
            Product::UDF => "UDF",
            Product::SXF => "SXF",
        }
    }

    /// NTD per index point. Only TX/MTX/TMF/SPF are used by the Rust engine; the
    /// US-index products are analysed in Python where their specs are documented.
    pub fn multiplier(self) -> f64 {
        match self {
            Product::TX => 200.0,
            Product::MTX => 50.0,
            Product::TMF => 10.0,
            Product::SPF => 200.0,
            Product::UNF => 50.0,
            Product::UDF => 20.0,
            Product::SXF => 100.0,
        }
    }

    pub fn tick(self) -> f64 {
        match self {
            Product::SPF => 0.25,
            Product::SXF => 0.5,
            _ => 1.0,
        }
    }

    /// Exchange trading + clearing fee per side (NTD) — the floor below which no broker can go.
    pub fn exchange_fee(self) -> f64 {
        match self {
            Product::TX => 20.0,
            Product::MTX => 12.5,
            _ => 8.0,
        }
    }

    /// TAIFEX original (initial) margin per lot, NTD, as published 2026-12-01.
    pub fn initial_margin(self) -> f64 {
        match self {
            Product::TX => 701_000.0,
            Product::MTX => 175_250.0,
            Product::TMF => 35_050.0,
            Product::SPF => 103_000.0,
            Product::UNF => 98_000.0,
            Product::UDF => 64_000.0,
            Product::SXF => 88_000.0,
        }
    }

    pub fn idx(self) -> usize {
        self as usize
    }
}
