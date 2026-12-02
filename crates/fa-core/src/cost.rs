use crate::instrument::Product;
use serde::{Deserialize, Serialize};

/// Futures transaction tax for stock-index futures: 0.002% of contract value per side,
/// also levied on the final-settlement value of positions held to expiry.
pub const TAX_RATE: f64 = 0.000_02;

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub enum CostScenario {
    /// High-volume API account: commission close to the exchange-fee floor.
    Low,
    /// Typical negotiated online retail rate.
    Base,
    /// Standard / small-account rate.
    High,
}

impl CostScenario {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "low" => Some(Self::Low),
            "base" => Some(Self::Base),
            "high" => Some(Self::High),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct CostModel {
    pub tax_rate: f64,
    /// Broker commission per side per lot (NTD), indexed by Product::idx().
    pub commission: [f64; 11],
    /// Commission charged when a position is cash-settled at expiry (most TW brokers charge it).
    pub settle_commission: [f64; 11],
    /// Extra adverse slippage per fill, in ticks, on top of the fill model.
    pub slip_ticks: f64,
}

impl CostModel {
    pub fn scenario(s: CostScenario) -> Self {
        // TAIFEX in NTD; CME (ES, MES, NQ, MNQ) all-in USD: low = direct-access broker
        // (IB-like), base = typical Taiwan 複委託 rate, high = standard rate.
        //                         TX    MTX   TMF   SPF   UNF   UDF   SXF   ES    MES   NQ    MNQ
        let c: [f64; 11] = match s {
            CostScenario::Low => [25.0, 15.0, 9.0, 12.0, 12.0, 12.0, 12.0, 2.25, 0.62, 2.25, 0.62],
            CostScenario::Base => [45.0, 22.0, 12.0, 20.0, 20.0, 20.0, 20.0, 6.0, 2.0, 6.0, 2.0],
            CostScenario::High => [70.0, 35.0, 18.0, 30.0, 30.0, 30.0, 30.0, 10.0, 3.0, 10.0, 3.0],
        };
        CostModel { tax_rate: TAX_RATE, commission: c, settle_commission: c, slip_ticks: 0.0 }
    }

    /// NTD cost of one side for one lot at `px`.
    pub fn side(&self, p: Product, px: f64) -> f64 {
        self.commission[p.idx()] + self.tax(p) * px * p.multiplier()
    }

    pub fn settle(&self, p: Product, px: f64) -> f64 {
        self.settle_commission[p.idx()] + self.tax(p) * px * p.multiplier()
    }

    /// Taiwan futures transaction tax applies to TAIFEX contracts only.
    fn tax(&self, p: Product) -> f64 {
        if p.is_taifex() { self.tax_rate } else { 0.0 }
    }

    /// Cost of one side expressed in index points of that product.
    pub fn side_points(&self, p: Product, px: f64) -> f64 {
        self.side(p, px) / p.multiplier()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tax_and_commission() {
        let c = CostModel::scenario(CostScenario::Base);
        // TX at 41,500: tax = 41,500*200*2e-5 = 166, + 45 commission
        assert!((c.side(Product::TX, 41_500.0) - 211.0).abs() < 1e-9);
        // TMF: 8.3 + 12 = 20.3 NTD = 2.03 points
        assert!((c.side_points(Product::TMF, 41_500.0) - 2.03).abs() < 1e-9);
    }

    #[test]
    fn commissions_above_exchange_floor() {
        for s in [CostScenario::Low, CostScenario::Base, CostScenario::High] {
            let c = CostModel::scenario(s);
            for p in Product::ALL {
                assert!(c.commission[p.idx()] >= p.exchange_fee(), "{p:?} {s:?}");
            }
        }
    }
}
