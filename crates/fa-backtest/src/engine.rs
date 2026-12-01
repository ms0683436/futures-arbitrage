//! Event-driven two-leg spread backtester on 1-second TAIFEX trade data.
//!
//! A "unit" is `na` lots of leg A against `nb` lots of leg B with na*multA == nb*multB
//! (TX:MTX = 1:4, TX:TMF = 1:20, MTX:TMF = 1:5) or 1:1 for calendar spreads.
//! dev = pA - pB - basis (index points). Short spread = sell A / buy B when dev is high.
//!
//! Realism rules:
//! * Signals at second s use trades with ts <= s only; orders become eligible at s+latency.
//! * Taker fill = first trade of the leg in an eligible second, +/- calibrated half-spread
//!   +/- slip ticks, capped at `participation` x traded lots of that second (rest waits =>
//!   partial fills and legging risk are simulated, the price can move against us).
//! * Maker fill (leg A only) = only when a trade prints strictly through our limit price;
//!   filled at our limit; the B hedge is then sent as a taker order.
//! * Expiring front contracts are cash-settled at a single final price (last trade of the day
//!   as proxy). For inter-product pairs both legs settle at the same price, so P&L is exact.
//!   Non-expiring legs (calendar spreads) are flattened as takers at 13:20 on expiry day.

use crate::data::{Day, LegKey, LegTrade};
use fa_core::taifex::is_day_session;
use fa_core::{CostModel, CostScenario};
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub enum Mode {
    TakerTaker,
    MakerTaker,
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub enum Sessions {
    Day,
    Night,
    Both,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Config {
    pub id: String,
    pub mode: Mode,
    pub a: LegKey,
    pub b: LegKey,
    pub na: u32,
    pub nb: u32,
    /// None => fair basis is 0 (same underlying & same expiry). Some(h) => EWMA, half-life h seconds.
    pub basis_halflife: Option<f64>,
    pub theta_in: f64,
    /// Short spread is closed when dev <= theta_out (long: dev >= -theta_out).
    /// theta_out = -theta_in => only opposite entries close positions (hold to expiry otherwise).
    pub theta_out: f64,
    pub max_units: i32,
    pub latency: i64,
    pub stale: i64,
    pub cost: CostScenario,
    pub half_spread_a: f64,
    pub half_spread_b: f64,
    pub slip_ticks: f64,
    pub participation: f64,
    pub sessions: Sessions,
    /// Override margin per unit (e.g. exchange calendar-spread margin). None => sum of outright margins.
    pub margin_per_unit: Option<f64>,
    /// TAIFEX 部位互抵: same-account, same-month opposite TX/MTX/TMF positions in the exact
    /// contract ratio can be offset through the broker (exchange accepts filings 07:00-14:30,
    /// effective immediately). Both legs are closed at the same day's settlement price and no
    /// commission is charged, so a completed unit's P&L is locked at entry and no exit trade
    /// (commission + tax) is paid. Only applies to inter-product pairs with the same expiry.
    #[serde(default)]
    pub offset: bool,
    /// Seconds between the last fill and the offset filing (manual/broker software step).
    #[serde(default = "default_offset_lag")]
    pub offset_lag: i64,
}

fn default_offset_lag() -> i64 {
    60
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct DayResult {
    pub date: u32,
    pub pnl: f64,
    pub costs: f64,
    pub fills: u32,
    pub units_traded: u32,
    pub max_abs_units: i32,
    pub end_units: i32,
    pub min_intraday_eq: f64,
    pub signals: u32,
    pub offset_units: u32,
}

#[derive(Clone, Copy, Debug)]
struct Taker {
    leg: usize, // 0 = A, 1 = B
    side: i32,  // +1 buy, -1 sell
    remaining: u32,
    active: i64,
}

#[derive(Clone, Copy, Debug)]
struct Quote {
    side: i32,
    px: f64,
    active: i64,
    remaining: u32,
    repl: Option<(f64, i64)>,
}

pub struct State {
    pub cash: f64,
    pub pos: [i64; 2], // lots per leg
    pub last: [f64; 2],
    pub last_ts: [i64; 2],
    pub basis: f64,
    pub basis_init: bool,
    pub units: i32, // intended unit position (negative = short spread)
    pub legs: [LegKey; 2],
    takers: Vec<Taker>,
    quotes: [Option<Quote>; 2], // [buy, sell]
    hedge_owed: i64,           // B lots still to be hedged from maker fills (signed side for B)
    pub cum_costs: f64,
    last_fill_ts: i64,
}

impl State {
    pub fn new(cfg: &Config) -> Self {
        State {
            cash: 0.0,
            pos: [0, 0],
            last: [f64::NAN; 2],
            last_ts: [i64::MIN / 2; 2],
            basis: 0.0,
            basis_init: false,
            units: 0,
            legs: [cfg.a, cfg.b],
            takers: Vec::new(),
            quotes: [None, None],
            hedge_owed: 0,
            cum_costs: 0.0,
            last_fill_ts: i64::MIN / 2,
        }
    }
    pub fn equity(&self) -> f64 {
        let mut e = self.cash;
        for i in 0..2 {
            if self.pos[i] != 0 && self.last[i].is_finite() {
                e += self.pos[i] as f64 * self.last[i] * self.legs[i].0.multiplier();
            }
        }
        e
    }
}

pub struct Engine<'a> {
    pub cfg: &'a Config,
    pub cm: CostModel,
}

impl<'a> Engine<'a> {
    pub fn new(cfg: &'a Config) -> Self {
        let mut cm = CostModel::scenario(cfg.cost);
        cm.slip_ticks = cfg.slip_ticks;
        Engine { cfg, cm }
    }

    pub fn margin_per_unit(&self) -> f64 {
        self.cfg.margin_per_unit.unwrap_or(
            self.cfg.na as f64 * self.cfg.a.0.initial_margin()
                + self.cfg.nb as f64 * self.cfg.b.0.initial_margin(),
        )
    }

    fn fill(&self, st: &mut State, leg: usize, side: i32, lots: u32, px: f64, res: &mut DayResult) {
        let p = st.legs[leg].0;
        let c = self.cm.side(p, px) * lots as f64;
        st.cash -= side as f64 * lots as f64 * px * p.multiplier() + c;
        st.cum_costs += c;
        res.costs += c;
        st.pos[leg] += side as i64 * lots as i64;
        res.fills += 1;
    }

    /// Removes matched opposite units from the book. Because na*multA == nb*multB the matched
    /// lots have zero net exposure, so closing both at the common settlement price leaves cash
    /// unchanged: the P&L was already locked in by the entry fills. Returns units offset.
    pub fn offset(&self, st: &mut State) -> u32 {
        let (na, nb) = (self.cfg.na as i64, self.cfg.nb as i64);
        if st.pos[0].signum() * st.pos[1].signum() >= 0 {
            return 0;
        }
        let k = (st.pos[0].abs() / na).min(st.pos[1].abs() / nb);
        if k == 0 {
            return 0;
        }
        debug_assert!((na as f64 * st.legs[0].0.multiplier() - nb as f64 * st.legs[1].0.multiplier()).abs() < 1e-9);
        let sa = st.pos[0].signum();
        st.pos[0] -= sa * k * na;
        st.pos[1] += sa * k * nb;
        st.units -= sa as i32 * k as i32;
        k as u32
    }

    /// Closes everything now as a taker at last price +/- (half-spread + 1 tick), with costs.
    /// Used when a walk-forward window ends with no tradable parameter (forced flat).
    pub fn liquidate(&self, st: &mut State, res: &mut DayResult) {
        if self.cfg.offset {
            res.offset_units += self.offset(st);
        }
        let hs = [self.cfg.half_spread_a, self.cfg.half_spread_b];
        for leg in 0..2 {
            if st.pos[leg] != 0 && st.last[leg].is_finite() {
                let side = -(st.pos[leg].signum() as i32);
                let px = st.last[leg] + side as f64 * (hs[leg] + st.legs[leg].0.tick());
                let lots = st.pos[leg].unsigned_abs() as u32;
                let e0 = st.equity();
                self.fill(st, leg, side, lots, px, res);
                res.pnl += st.equity() - e0;
            }
        }
        st.takers.clear();
        st.quotes = [None, None];
        st.hedge_owed = 0;
        st.units = 0;
    }

    fn pending(&self, st: &State) -> bool {
        !st.takers.is_empty() || st.hedge_owed != 0
    }

    pub fn run_day(&self, day: &Day, st: &mut State) -> DayResult {
        let cfg = self.cfg;
        let mut res = DayResult { date: day.date, min_intraday_eq: 0.0, ..Default::default() };
        // Switch contracts after an expiry: the state is flat by construction.
        let a_tr: &[LegTrade] = day.leg(cfg.a);
        let b_tr: &[LegTrade] = day.leg(cfg.b);
        let eq_start = st.equity_or_cash();
        let expiring = |k: LegKey| k.1 == 0 && day.front_expires.contains(&k.0);
        let expiry_day = expiring(cfg.a) || expiring(cfg.b);
        let cutoff = day.midnight + 13 * 3600 + 20 * 60;
        let tick_a = cfg.a.0.tick();
        let tick_b = cfg.b.0.tick();
        let hs = [cfg.half_spread_a, cfg.half_spread_b];
        let ticks = [tick_a, tick_b];
        let hl = cfg.basis_halflife;
        let (mut ia, mut ib) = (0usize, 0usize);
        let mut prev_basis_ts = i64::MIN;
        let mut flattened = false;

        while ia < a_tr.len() || ib < b_tr.len() {
            let s = match (a_tr.get(ia), b_tr.get(ib)) {
                (Some(x), Some(y)) => x.ts.min(y.ts),
                (Some(x), None) => x.ts,
                (None, Some(y)) => y.ts,
                _ => break,
            };
            let ja = a_tr[ia..].iter().take_while(|t| t.ts == s).count() + ia;
            let jb = b_tr[ib..].iter().take_while(|t| t.ts == s).count() + ib;
            let sec = [&a_tr[ia..ja], &b_tr[ib..jb]];

            // 1. taker orders eligible now
            let mut k = 0;
            while k < st.takers.len() {
                let o = st.takers[k];
                let tr = sec[o.leg];
                if o.active <= s && !tr.is_empty() {
                    let vol: u32 = tr.iter().map(|t| t.lots).sum();
                    let cap = ((vol as f64 * cfg.participation).floor() as u32).max(1);
                    let q = o.remaining.min(cap);
                    let px = tr[0].px + o.side as f64 * (hs[o.leg] + cfg.slip_ticks * ticks[o.leg]);
                    self.fill(st, o.leg, o.side, q, px, &mut res);
                    st.last_fill_ts = s;
                    st.takers[k].remaining -= q;
                    if st.takers[k].remaining == 0 {
                        st.takers.remove(k);
                        continue;
                    }
                }
                k += 1;
            }

            // 2. maker quotes on leg A
            if cfg.mode == Mode::MakerTaker {
                for qi in 0..2 {
                    let Some(mut q) = st.quotes[qi] else { continue };
                    if let Some((npx, act)) = q.repl {
                        if act <= s {
                            q.px = npx;
                            q.repl = None;
                        }
                    }
                    if q.active <= s {
                        let through: u32 = sec[0]
                            .iter()
                            .filter(|t| if q.side < 0 { t.px > q.px } else { t.px < q.px })
                            .map(|t| t.lots)
                            .sum();
                        let fq = through.min(q.remaining);
                        if fq > 0 {
                            self.fill(st, 0, q.side, fq, q.px, &mut res);
                            st.last_fill_ts = s;
                            q.remaining -= fq;
                            if q.remaining == 0 {
                                // unit complete -> hedge B
                                st.hedge_owed += -(q.side as i64) * cfg.nb as i64;
                                st.units += q.side;
                                res.units_traded += 1;
                                // the opposite quote may hold a partial fill: unwind it as taker
                                if let Some(o) = st.quotes[1 - qi] {
                                    let partial = cfg.na - o.remaining;
                                    if partial > 0 {
                                        st.takers.push(Taker { leg: 0, side: -o.side, remaining: partial, active: s + cfg.latency });
                                    }
                                }
                                st.quotes = [None, None];
                                let side = st.hedge_owed.signum() as i32;
                                st.takers.push(Taker {
                                    leg: 1,
                                    side,
                                    remaining: st.hedge_owed.unsigned_abs() as u32,
                                    active: s + cfg.latency,
                                });
                                st.hedge_owed = 0;
                                break;
                            }
                        }
                    }
                    st.quotes[qi] = Some(q);
                }
            }

            // 3. last prices
            if let Some(t) = sec[0].last() {
                st.last[0] = t.px;
                st.last_ts[0] = s;
            }
            if let Some(t) = sec[1].last() {
                st.last[1] = t.px;
                st.last_ts[1] = s;
            }
            let fresh = s - st.last_ts[0] <= cfg.stale && s - st.last_ts[1] <= cfg.stale;

            // 4. basis
            if let Some(h) = hl {
                if fresh {
                    let x = st.last[0] - st.last[1];
                    if !st.basis_init {
                        st.basis = x;
                        st.basis_init = true;
                    } else {
                        let dt = (s - prev_basis_ts).max(1) as f64;
                        let w = 1.0 - 0.5f64.powf(dt / h);
                        st.basis += w * (x - st.basis);
                    }
                    prev_basis_ts = s;
                }
            }

            // 5. expiry-day flattening of non-expiring legs (calendar spreads)
            if expiry_day && s >= cutoff && !flattened {
                st.quotes = [None, None];
                st.takers.clear();
                for leg in 0..2 {
                    let key = st.legs[leg];
                    if !expiring(key) && st.pos[leg] != 0 {
                        st.takers.push(Taker {
                            leg,
                            side: -(st.pos[leg].signum() as i32),
                            remaining: st.pos[leg].unsigned_abs() as u32,
                            active: s + cfg.latency,
                        });
                    }
                }
                flattened = true;
            }

            // 6a. position offset (部位互抵) inside the exchange's filing window
            if cfg.offset && st.takers.is_empty() && st.hedge_owed == 0 && s - st.last_fill_ts >= cfg.offset_lag {
                let sod = (s - day.midnight).rem_euclid(86_400);
                if (7 * 3600..=14 * 3600 + 30 * 60).contains(&sod) {
                    res.offset_units += self.offset(st);
                }
            }

            // 6. decisions
            let in_session = match cfg.sessions {
                Sessions::Both => true,
                Sessions::Day => is_day_session(s),
                Sessions::Night => !is_day_session(s),
            };
            let can_trade = in_session && fresh && !(expiry_day && s >= cutoff - 20 * 60) && st.basis_init_or(hl.is_none());
            if can_trade {
                let basis = if hl.is_some() { st.basis } else { 0.0 };
                let dev = st.last[0] - st.last[1] - basis;
                match cfg.mode {
                    Mode::TakerTaker => {
                        if !self.pending(st) {
                            let mut dir = 0;
                            if (dev >= cfg.theta_in && st.units > -cfg.max_units) || (st.units > 0 && dev >= -cfg.theta_out) {
                                dir = -1;
                            } else if (dev <= -cfg.theta_in && st.units < cfg.max_units) || (st.units < 0 && dev <= cfg.theta_out) {
                                dir = 1;
                            }
                            if dir != 0 {
                                res.signals += 1;
                                res.units_traded += 1;
                                st.units += dir;
                                st.takers.push(Taker { leg: 0, side: dir, remaining: cfg.na, active: s + cfg.latency });
                                st.takers.push(Taker { leg: 1, side: -dir, remaining: cfg.nb, active: s + cfg.latency });
                            }
                        }
                    }
                    Mode::MakerTaker => {
                        if !self.pending(st) {
                            let fair = st.last[1] + basis;
                            // buy A: open long if units<max (dev <= -theta_in), close short at dev <= theta_out
                            let buy_px = if st.units < 0 {
                                Some(fair + cfg.theta_out)
                            } else if st.units < cfg.max_units {
                                Some(fair - cfg.theta_in)
                            } else {
                                None
                            };
                            let sell_px = if st.units > 0 {
                                Some(fair - cfg.theta_out)
                            } else if st.units > -cfg.max_units {
                                Some(fair + cfg.theta_in)
                            } else {
                                None
                            };
                            // no clipping to the last trade: a resting order is never "chased"; if it is marketable it fills at its own (worse) limit
                            let want = [
                                buy_px.map(|p| (p / tick_a).floor() * tick_a),
                                sell_px.map(|p| (p / tick_a).ceil() * tick_a),
                            ];
                            for qi in 0..2 {
                                let side = if qi == 0 { 1 } else { -1 };
                                match (want[qi], st.quotes[qi].as_mut()) {
                                    (None, _) => st.quotes[qi] = None,
                                    (Some(p), None) => {
                                        st.quotes[qi] = Some(Quote { side, px: p, active: s + cfg.latency, remaining: cfg.na, repl: None });
                                    }
                                    (Some(p), Some(q)) => {
                                        let cur = q.repl.map(|r| r.0).unwrap_or(q.px);
                                        if (cur - p).abs() > 1e-9 {
                                            q.repl = Some((p, s + cfg.latency));
                                            // a partially filled quote keeps its remaining size
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
            res.max_abs_units = res.max_abs_units.max(st.units.abs());
            if st.pos != [0, 0] {
                let e = st.equity() - eq_start;
                res.min_intraday_eq = res.min_intraday_eq.min(e);
            }
            ia = ja;
            ib = jb;
        }

        // Unfilled taker orders at end of day stay pending into the next day (realistic: the
        // hedge must still be done), except on expiry where expiring legs settle below.
        if expiry_day {
            st.quotes = [None, None];
            st.takers.retain(|o| !expiring(st.legs[o.leg]));
            for leg in 0..2 {
                let key = st.legs[leg];
                if expiring(key) && st.pos[leg] != 0 {
                    // final settlement: both expiring legs settle at the same price
                    let f = if expiring(st.legs[1]) { st.last[1] } else { st.last[leg] };
                    let p = key.0;
                    let lots = st.pos[leg].unsigned_abs() as f64;
                    let c = self.cm.settle(p, f) * lots;
                    st.cash += st.pos[leg] as f64 * f * p.multiplier() - c;
                    st.cum_costs += c;
                    res.costs += c;
                    st.pos[leg] = 0;
                }
            }
            // any residual (e.g. an unfilled calendar flatten) is closed at last price + half spread
            for leg in 0..2 {
                if st.pos[leg] != 0 {
                    let side = -(st.pos[leg].signum() as i32);
                    let px = st.last[leg] + side as f64 * (hs[leg] + 2.0 * ticks[leg]);
                    let lots = st.pos[leg].unsigned_abs() as u32;
                    self.fill(st, leg, side, lots, px, &mut res);
                }
            }
            st.takers.clear();
            st.units = 0;
            st.basis_init = false;
            st.last = [f64::NAN; 2];
            st.last_ts = [i64::MIN / 2; 2];
        }
        res.end_units = st.units;
        res.pnl = st.equity_or_cash() - eq_start;
        res
    }
}

impl State {
    /// Drops resting quotes (used when the walk-forward switches parameter sets: quotes
    /// belong to the old parameters; positions and pending hedges carry over).
    pub fn clear_quotes(&mut self) {
        self.quotes = [None, None];
    }
    pub fn is_flat(&self) -> bool {
        self.pos == [0, 0] && self.takers.is_empty()
    }
    fn equity_or_cash(&self) -> f64 {
        self.equity()
    }
    fn basis_init_or(&self, no_basis: bool) -> bool {
        no_basis || self.basis_init
    }
}

/// Runs a config over all days; positions/state carry across days.
pub fn run(cfg: &Config, days: &[Day]) -> (Vec<DayResult>, f64) {
    let eng = Engine::new(cfg);
    let mut st = State::new(cfg);
    let out = days
        .iter()
        .filter(|d| !d.leg(cfg.a).is_empty() && !d.leg(cfg.b).is_empty())
        .map(|d| {
            // When the front month rolls, the leg keys point to new contracts. Positions are
            // flat after expiry processing, so only the price memory must be reset.
            eng.run_day(d, &mut st)
        })
        .collect();
    (out, eng.margin_per_unit())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::data::{Day, LegTrade};
    use fa_core::Product;
    use std::collections::HashMap;

    fn cfg(mode: Mode) -> Config {
        Config {
            id: "t".into(),
            mode,
            a: (Product::MTX, 0),
            b: (Product::TX, 0),
            na: 4,
            nb: 1,
            basis_halflife: None,
            theta_in: 5.0,
            theta_out: -5.0,
            max_units: 1,
            latency: 1,
            stale: 5,
            cost: CostScenario::Base,
            half_spread_a: 0.0,
            half_spread_b: 0.0,
            slip_ticks: 0.0,
            participation: 1.0,
            sessions: Sessions::Both,
            margin_per_unit: None,
            offset: false,
            offset_lag: 60,
        }
    }

    fn day(a: &[(i64, f64, u32)], b: &[(i64, f64, u32)], expires: bool) -> Day {
        let mid = fa_core::taifex::ymd_hms_to_ts(20261216, 0);
        let mk = |v: &[(i64, f64, u32)]| v.iter().map(|&(t, px, lots)| LegTrade { ts: mid + 9 * 3600 + t, px, lots }).collect::<Vec<_>>();
        let mut legs = HashMap::new();
        legs.insert((Product::MTX, 0u8), mk(a));
        legs.insert((Product::TX, 0u8), mk(b));
        let mut exps = HashMap::new();
        exps.insert(Product::MTX, (202612, 202701));
        exps.insert(Product::TX, (202612, 202701));
        Day {
            date: 20261216,
            legs,
            exps,
            front_expires: if expires { vec![Product::MTX, Product::TX] } else { vec![] },
            spread_trades: vec![],
            midnight: mid,
        }
    }

    /// MTX trades 10 pts rich at t=0; fills happen at t=1 (latency), positions converge at
    /// expiry: P&L must equal the edge captured at fill prices minus all costs, exactly.
    #[test]
    fn taker_convergence_exact() {
        let c = cfg(Mode::TakerTaker);
        let d = day(&[(0, 41_010.0, 5), (1, 41_008.0, 5), (2, 41_000.0, 5)], &[(0, 41_000.0, 5), (1, 41_001.0, 5), (2, 41_000.0, 5)], true);
        let eng = Engine::new(&c);
        let mut st = State::new(&c);
        let r = eng.run_day(&d, &mut st);
        // filled at t=1: sold 4 MTX @41008, bought 1 TX @41001 -> 7 pts * 200 NTD = 1400
        let cm = CostModel::scenario(CostScenario::Base);
        let costs = 4.0 * cm.side(Product::MTX, 41_008.0) + cm.side(Product::TX, 41_001.0)
            + 4.0 * cm.settle(Product::MTX, 41_000.0) + cm.settle(Product::TX, 41_000.0);
        assert!((r.pnl - (1400.0 - costs)).abs() < 1e-6, "pnl {} expected {}", r.pnl, 1400.0 - costs);
        assert_eq!(st.pos, [0, 0]);
    }

    /// No same-second execution: a deviation that exists only in the last second is never traded.
    #[test]
    fn no_lookahead() {
        let c = cfg(Mode::TakerTaker);
        let d = day(&[(0, 41_000.0, 5), (1, 41_020.0, 5)], &[(0, 41_000.0, 5), (1, 41_000.0, 5)], false);
        let eng = Engine::new(&c);
        let mut st = State::new(&c);
        let r = eng.run_day(&d, &mut st);
        assert_eq!(r.fills, 0);
        assert_eq!(st.pos, [0, 0]);
        assert_eq!(st.takers.len(), 2, "orders must still be pending for the next second");
    }

    /// Maker fills require a trade strictly through the limit price.
    #[test]
    fn maker_strict_through() {
        let c = cfg(Mode::MakerTaker);
        // quote sell 4 MTX at TX+5 = 41005 from t=1; t=1 prints AT 41005 (no fill), t=2 prints 41006 x3 (partial), t=3 x1 more
        let d = day(
            &[(0, 41_000.0, 1), (1, 41_005.0, 9), (2, 41_006.0, 3), (3, 41_006.0, 1), (4, 41_000.0, 1), (5, 41_000.0, 1)],
            &[(0, 41_000.0, 1), (1, 41_000.0, 1), (2, 41_000.0, 1), (3, 41_000.0, 1), (4, 41_000.0, 1), (5, 41_000.0, 1)],
            false,
        );
        let eng = Engine::new(&c);
        let mut st = State::new(&c);
        eng.run_day(&d, &mut st);
        assert_eq!(st.pos, [-4, 1]);
        assert_eq!(st.units, -1);
    }

    /// Offset mode: the unit is locked at entry and offset during the 07:00-14:30 window, so the
    /// only costs are entry costs (no settlement tax / commission), and P&L equals the entry edge.
    #[test]
    fn offset_locks_entry_edge() {
        let mut c = cfg(Mode::TakerTaker);
        c.offset = true;
        c.theta_out = -c.theta_in;
        // the unit fills at t=1; the deviation is gone by t=2; the offset is filed at t>=61
        let d = day(
            &[(0, 41_010.0, 5), (1, 41_008.0, 5), (2, 41_000.0, 5), (100, 41_050.0, 1)],
            &[(0, 41_000.0, 5), (1, 41_001.0, 5), (2, 41_000.0, 5), (100, 41_050.0, 1)],
            false,
        );
        let eng = Engine::new(&c);
        let mut st = State::new(&c);
        let r = eng.run_day(&d, &mut st);
        let cm = CostModel::scenario(CostScenario::Base);
        let costs = 4.0 * cm.side(Product::MTX, 41_008.0) + cm.side(Product::TX, 41_001.0);
        assert!((r.pnl - (1400.0 - costs)).abs() < 1e-6, "pnl {} expected {}", r.pnl, 1400.0 - costs);
        assert_eq!(r.offset_units, 1);
        assert_eq!(st.pos, [0, 0]);
    }

    /// With zero deviation and costs, nothing trades and P&L is zero.
    #[test]
    fn flat_market_no_trades() {
        let c = cfg(Mode::TakerTaker);
        let d = day(&[(0, 41_000.0, 5), (1, 41_000.0, 5)], &[(0, 41_000.0, 5), (1, 41_000.0, 5)], false);
        let eng = Engine::new(&c);
        let mut st = State::new(&c);
        let r = eng.run_day(&d, &mut st);
        assert_eq!(r.fills, 0);
        assert_eq!(r.pnl, 0.0);
    }
}
