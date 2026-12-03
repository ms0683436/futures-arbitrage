//! Event-driven simulator for TX/MTX/TMF arbitrage with TAIFEX 部位互抵 on normalized
//! book/trade events (fa_core::md). Source-agnostic: Shioaji (exchange timestamps in µs)
//! or MIS (≈0.5 s polling, where only latencies ≥ 500 ms mean anything).
//!
//! Timeline for one attempt with latency L (signal -> order at the exchange):
//! * t: a book event makes "sell X at bids, buy Y at asks" (5-level VWAP, after any
//!   liquidity we already took) worth more than the entry cost for q* units.
//! * t+L: the orders reach the book as it is at t+L, i.e. after every event with ts <= t+L.
//!   - `Both`: an IOC limit on each leg at the worst price used at t.
//!   - `SmallFirst` / `BigFirst`: an IOC limit on one leg only. Whatever fills is
//!     hedged on the other leg by a marketable order arriving at fill time + L.
//! * Lots that do not form whole units are unwound by marketable orders (arrival + L).
//!   Marketable orders walk the 5 levels. When the depth runs out, the remainder keeps
//!   working and fills against later book updates of that contract. No synthetic
//!   "worst + n ticks" price is ever used.
//!
//! Inventory and capital: matched units stay on the book until offset. Offsets happen
//! inside the exchange window (07:00-14:30 Taipei), only for the same delivery month and
//! never for weekly contracts, and only `offset_lag` after the last fill. Night-session
//! units therefore wait for the morning. New units are blocked when open units x margin
//! would exceed `capital`. Liquidity we consumed is subtracted from later snapshots of the
//! same price level for `consume_ttl`, so it is not traded twice.

use fa_core::md::{self, Kind, MdEvent, LV};
use fa_core::{CostModel, CostScenario, Product};
use serde::Serialize;
use std::collections::{BinaryHeap, HashMap};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
pub enum Policy {
    Both,
    SmallFirst,
    BigFirst,
}

#[derive(Clone, Debug)]
pub struct HfCfg {
    pub small: Product,
    pub big: Product,
    pub ns: i64,
    pub nb: i64,
    pub latency: i64,
    pub policy: Policy,
    pub cost: CostScenario,
    pub offset: bool,
    pub offset_lag: i64,
    pub capital: f64,
    pub margin_one_side: bool,
    pub max_age: i64,
    pub consume_ttl: i64,
    pub qmax: i64,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct HfResult {
    pub signals: u64,
    pub blocked_capital: u64,
    pub units_signalled: i64,
    pub units_matched: i64,
    pub legged_attempts: u64,
    pub observed_edge: f64,
    pub pnl: f64,
    pub costs: f64,
    pub offset_units: i64,
    pub max_open_units: i64,
    pub residual_lots_end: i64,
    pub hours: f64,
    /// margin tied up by open units, integrated over wall-clock time (NTD x hours),
    /// including the wait from a night-session fill to the next 07:00 offset window
    pub margin_ntd_hours: f64,
    pub peak_margin: f64,
}

#[derive(Clone, Debug, Serialize)]
pub struct AttemptLog {
    pub t_signal: i64,
    pub month: String,
    pub dir: i32,
    pub q: i64,
    pub observed_net: f64,
    pub units_matched: i64,
    pub legged: bool,
    pub cash: f64,
    pub costs: f64,
}

#[derive(Clone)]
struct Book {
    bid: [(f64, i64); LV],
    ask: [(f64, i64); LV],
    ts: i64,
}

#[derive(Clone, Debug)]
enum Action {
    Ioc { att: usize, legs: Vec<(String, i32, i64, f64)> }, // (sym, side, lots, limit)
    Market { att: usize, sym: String, side: i32, lots: i64 },
}

struct Due(i64, u64, Action);
impl PartialEq for Due {
    fn eq(&self, o: &Self) -> bool {
        (self.0, self.1) == (o.0, o.1)
    }
}
impl Eq for Due {}
impl PartialOrd for Due {
    fn partial_cmp(&self, o: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(o))
    }
}
impl Ord for Due {
    fn cmp(&self, o: &Self) -> std::cmp::Ordering {
        (o.0, o.1).cmp(&(self.0, self.1)) // min-heap on (time, seq)
    }
}

struct AttemptState {
    log: AttemptLog,
    small: String,
    big: String,
    first_n: i64,
    other_n: i64,
}

pub struct Sim<'a> {
    cfg: &'a HfCfg,
    cm: CostModel,
    books: HashMap<String, Book>,
    consumed: HashMap<(String, i32, i64), (i64, i64)>, // (sym, side of book, price*100) -> (qty, expiry)
    pos: HashMap<String, i64>,
    queue: BinaryHeap<Due>,
    seq: u64,
    working: Vec<(usize, String, i32, i64)>, // marketable remainders (att, sym, side, lots)
    attempts: Vec<AttemptState>,
    last_fill: i64,
    pub res: HfResult,
}

fn prod_of(sym: &str) -> Option<Product> {
    Product::from_code(md::split_sym(sym)?.0)
}

impl<'a> Sim<'a> {
    pub fn new(cfg: &'a HfCfg) -> Self {
        Sim {
            cfg,
            cm: CostModel::scenario(cfg.cost),
            books: HashMap::new(),
            consumed: HashMap::new(),
            pos: HashMap::new(),
            queue: BinaryHeap::new(),
            seq: 0,
            working: Vec::new(),
            attempts: Vec::new(),
            last_fill: i64::MIN / 2,
            res: HfResult::default(),
        }
    }

    fn margin_per_unit(&self) -> f64 {
        let a = self.cfg.ns as f64 * self.cfg.small.initial_margin();
        let b = self.cfg.nb as f64 * self.cfg.big.initial_margin();
        if self.cfg.margin_one_side { a.max(b) } else { a + b }
    }

    fn avail(&self, sym: &str, side: i32, px: f64, size: i64, now: i64) -> i64 {
        match self.consumed.get(&(sym.to_string(), side, (px * 100.0).round() as i64)) {
            Some(&(q, exp)) if exp > now => (size - q).max(0),
            _ => size,
        }
    }

    /// Takes liquidity: side +1 buys from asks, -1 sells into bids. `limit` None = marketable.
    fn take(&mut self, att: usize, sym: &str, side: i32, lots: i64, limit: Option<f64>, now: i64) -> i64 {
        let Some(b) = self.books.get(sym).cloned() else { return 0 };
        let levels = if side > 0 { b.ask } else { b.bid };
        let book_side = -side; // buys consume the ask side (-1 tag), sells the bid side (+1 tag)
        let p = prod_of(sym).expect("product");
        let mut filled = 0;
        for (px, sz) in levels {
            if filled >= lots || px <= 0.0 || sz <= 0 {
                break;
            }
            if let Some(l) = limit {
                if (side > 0 && px > l + 1e-9) || (side < 0 && px < l - 1e-9) {
                    break;
                }
            }
            let a = self.avail(sym, book_side, px, sz, now);
            let q = a.min(lots - filled);
            if q <= 0 {
                continue;
            }
            filled += q;
            let key = (sym.to_string(), book_side, (px * 100.0).round() as i64);
            let e = self.consumed.entry(key).or_insert((0, 0));
            if e.1 <= now {
                *e = (0, 0);
            }
            *e = (e.0 + q, now + self.cfg.consume_ttl);
            let c = self.cm.side(p, px) * q as f64;
            let cash = -(side as f64) * q as f64 * px * p.multiplier();
            self.res.pnl += cash - c;
            self.res.costs += c;
            self.attempts[att].log.cash += cash;
            self.attempts[att].log.costs += c;
            *self.pos.entry(sym.to_string()).or_insert(0) += side as i64 * q;
        }
        if filled > 0 {
            self.last_fill = now;
        }
        filled
    }

    fn schedule(&mut self, t: i64, a: Action) {
        self.seq += 1;
        self.queue.push(Due(t, self.seq, a));
    }

    fn pending(&self) -> bool {
        !self.queue.is_empty() || !self.working.is_empty()
    }

    fn run_action(&mut self, now: i64, a: Action) {
        match a {
            Action::Market { att, sym, side, lots } => {
                let f = self.take(att, &sym, side, lots, None, now);
                if f < lots {
                    self.working.push((att, sym, side, lots - f));
                }
            }
            Action::Ioc { att, legs } => {
                let fills: Vec<i64> = legs.iter().map(|(s, sd, l, lim)| self.take(att, s, *sd, *l, Some(*lim), now)).collect();
                let st = &self.attempts[att];
                let (small, big, n_first, n_other) = (st.small.clone(), st.big.clone(), st.first_n, st.other_n);
                if legs.len() == 2 {
                    // Both: legs[0] = small product leg, legs[1] = big
                    let (fs, fb) = (fills[0], fills[1]);
                    let units = (fs / self.cfg.ns).min(fb / self.cfg.nb);
                    self.attempts[att].log.units_matched = units;
                    let (rs, rb) = (fs - units * self.cfg.ns, fb - units * self.cfg.nb);
                    if rs > 0 || rb > 0 {
                        self.attempts[att].log.legged = true;
                    }
                    if rs > 0 {
                        self.schedule(now + self.cfg.latency, Action::Market { att, sym: small, side: -legs[0].1, lots: rs });
                    }
                    if rb > 0 {
                        self.schedule(now + self.cfg.latency, Action::Market { att, sym: big, side: -legs[1].1, lots: rb });
                    }
                } else {
                    // one leg first: hedge whole units on the other leg, unwind the leftover
                    let (sym0, side0, _, _) = legs[0].clone();
                    let f = fills[0];
                    let units = f / n_first;
                    let left = f - units * n_first;
                    let other = if sym0 == small { big } else { small };
                    self.attempts[att].log.units_matched = units;
                    if units > 0 {
                        self.schedule(now + self.cfg.latency, Action::Market { att, sym: other, side: -side0, lots: units * n_other });
                    }
                    if left > 0 {
                        self.attempts[att].log.legged = true;
                        self.schedule(now + self.cfg.latency, Action::Market { att, sym: sym0, side: -side0, lots: left });
                    }
                }
            }
        }
    }

    fn retry_working(&mut self, sym: &str, now: i64) {
        let mut keep = Vec::new();
        for (att, s, side, lots) in std::mem::take(&mut self.working) {
            if s == sym {
                let f = self.take(att, &s, side, lots, None, now);
                if f < lots {
                    keep.push((att, s, side, lots - f));
                }
            } else {
                keep.push((att, s, side, lots));
            }
        }
        self.working = keep;
    }

    fn open_units(&self) -> i64 {
        // per delivery month: units = max(|small|/ns, |big|/nb), rounded up (residuals count)
        let mut by_month: HashMap<String, (i64, i64)> = HashMap::new();
        for (s, &q) in &self.pos {
            let Some((p, m)) = md::split_sym(s) else { continue };
            let e = by_month.entry(m.to_string()).or_insert((0, 0));
            if p == self.cfg.small.code() {
                e.0 = q;
            } else if p == self.cfg.big.code() {
                e.1 = q;
            }
        }
        by_month
            .values()
            .map(|&(a, b)| ((a.abs() + self.cfg.ns - 1) / self.cfg.ns).max((b.abs() + self.cfg.nb - 1) / self.cfg.nb))
            .sum()
    }

    /// Earliest time >= `from` inside the exchange's offset filing window (07:00-14:30
    /// Taipei, Monday to Friday).
    fn next_offset_time(from: i64) -> i64 {
        const S: i64 = 1_000_000_000;
        let (open, close) = (7 * 3600, 14 * 3600 + 30 * 60);
        let local = from.div_euclid(S) + 8 * 3600;
        let mut day = local.div_euclid(86_400);
        let mut sod = local.rem_euclid(86_400);
        for _ in 0..10 {
            let weekday = (day + 4).rem_euclid(7); // 1970-01-01 was a Thursday; 0 = Sunday
            if (1..=5).contains(&weekday) && sod <= close {
                let t = day * 86_400 + sod.max(open) - 8 * 3600;
                return (t * S).max(from);
            }
            day += 1;
            sod = 0;
        }
        from
    }

    fn integrate_margin(&mut self, from: i64, to: i64) {
        if to > from {
            self.res.margin_ntd_hours += self.open_units() as f64 * self.margin_per_unit() * (to - from) as f64 / 3.6e12;
        }
    }

    fn try_offset(&mut self, now: i64) {
        if !self.cfg.offset || self.pending() || now - self.last_fill < self.cfg.offset_lag {
            return;
        }
        let sod = md::taipei_sod(now);
        if !(7 * 3600..=14 * 3600 + 30 * 60).contains(&sod) {
            return;
        }
        self.offset_now();
    }

    fn offset_now(&mut self) {
        let months: Vec<String> = self.pos.keys().filter_map(|s| md::split_sym(s).map(|(_, m)| m.to_string())).collect();
        for m in months {
            let (s, b) = (format!("{}{m}", self.cfg.small.code()), format!("{}{m}", self.cfg.big.code()));
            if !md::same_month_offsettable(&s, &b) {
                continue;
            }
            let (ps, pb) = (*self.pos.get(&s).unwrap_or(&0), *self.pos.get(&b).unwrap_or(&0));
            if ps.signum() * pb.signum() >= 0 {
                continue;
            }
            let k = (ps.abs() / self.cfg.ns).min(pb.abs() / self.cfg.nb);
            if k > 0 {
                // zero net exposure: closing both at the same settlement price moves no cash
                *self.pos.get_mut(&s).unwrap() -= ps.signum() * k * self.cfg.ns;
                *self.pos.get_mut(&b).unwrap() -= pb.signum() * k * self.cfg.nb;
                self.res.offset_units += k;
            }
        }
    }

    fn best_q(&self, sell: &str, buy: &str, n_sell: i64, n_buy: i64, now: i64) -> (i64, f64, f64, f64) {
        let (bs, bb) = (&self.books[sell], &self.books[buy]);
        let (psell, pbuy) = (prod_of(sell).unwrap(), prod_of(buy).unwrap());
        let mut best = (0, 0.0, 0.0, 0.0);
        for q in 1..=self.cfg.qmax {
            let walk = |lv: &[(f64, i64); LV], sym: &str, tag: i32, lots: i64| {
                let (mut f, mut tot, mut worst) = (0i64, 0.0, 0.0);
                for &(px, sz) in lv {
                    if f >= lots || px <= 0.0 || sz <= 0 {
                        break;
                    }
                    let a = self.avail(sym, tag, px, sz, now).min(lots - f);
                    if a > 0 {
                        f += a;
                        tot += a as f64 * px;
                        worst = px;
                    }
                }
                (f, tot, worst)
            };
            let (fs, ts, ws) = walk(&bs.bid, sell, 1, q * n_sell);
            let (fb, tb, wb) = walk(&bb.ask, buy, -1, q * n_buy);
            if fs < q * n_sell || fb < q * n_buy {
                break;
            }
            let edge = ts * psell.multiplier() - tb * pbuy.multiplier();
            let mut cost = (q * n_sell) as f64 * self.cm.side(psell, ts / (q * n_sell) as f64)
                + (q * n_buy) as f64 * self.cm.side(pbuy, tb / (q * n_buy) as f64);
            if !self.cfg.offset {
                cost *= 2.0; // held to final settlement: tax + settlement commission again
            }
            if edge - cost > best.1 {
                best = (q, edge - cost, ws, wb);
            }
        }
        best
    }

    fn detect(&mut self, month: &str, now: i64) {
        let s = format!("{}{month}", self.cfg.small.code());
        let b = format!("{}{month}", self.cfg.big.code());
        if !md::same_month_offsettable(&s, &b) || self.pending() {
            return;
        }
        let (Some(bs), Some(bb)) = (self.books.get(&s), self.books.get(&b)) else { return };
        if now - bs.ts > self.cfg.max_age || now - bb.ts > self.cfg.max_age {
            return;
        }
        for dir in [1, -1] {
            // dir +1: sell small / buy big; -1: sell big / buy small
            let (sell, buy, n_sell, n_buy) = if dir == 1 { (&s, &b, self.cfg.ns, self.cfg.nb) } else { (&b, &s, self.cfg.nb, self.cfg.ns) };
            let (q, net, lsell, lbuy) = self.best_q(sell, buy, n_sell, n_buy, now);
            if q == 0 {
                continue;
            }
            self.res.signals += 1;
            let max_units = (self.cfg.capital / self.margin_per_unit()).floor() as i64;
            let room = max_units - self.open_units();
            if room <= 0 {
                self.res.blocked_capital += 1;
                continue;
            }
            let q = q.min(room);
            self.res.units_signalled += q;
            self.res.observed_edge += net;
            let att = self.attempts.len();
            let (first_n, other_n) = match self.cfg.policy {
                Policy::BigFirst => (self.cfg.nb, self.cfg.ns),
                _ => (self.cfg.ns, self.cfg.nb),
            };
            self.attempts.push(AttemptState {
                log: AttemptLog { t_signal: now, month: month.to_string(), dir, q, observed_net: net, units_matched: 0, legged: false, cash: 0.0, costs: 0.0 },
                small: s.clone(),
                big: b.clone(),
                first_n,
                other_n,
            });
            let small_leg = if dir == 1 { (s.clone(), -1, q * self.cfg.ns, lsell) } else { (s.clone(), 1, q * self.cfg.ns, lbuy) };
            let big_leg = if dir == 1 { (b.clone(), 1, q * self.cfg.nb, lbuy) } else { (b.clone(), -1, q * self.cfg.nb, lsell) };
            let legs = match self.cfg.policy {
                Policy::Both => vec![small_leg, big_leg],
                Policy::SmallFirst => vec![small_leg],
                Policy::BigFirst => vec![big_leg],
            };
            self.schedule(now + self.cfg.latency, Action::Ioc { att, legs });
            return; // one attempt at a time
        }
    }

    fn run_due(&mut self, t: i64, inclusive: bool) {
        while let Some(d) = self.queue.peek() {
            if d.0 > t || (!inclusive && d.0 == t) {
                break;
            }
            let Due(at, _, a) = self.queue.pop().unwrap();
            self.run_action(at, a);
        }
    }

    pub fn run(mut self, events: &[MdEvent]) -> (HfResult, Vec<AttemptLog>) {
        let (sp, bp) = (self.cfg.small.code(), self.cfg.big.code());
        let mut prev_ts: Option<i64> = None;
        let mut margin_ts: Option<i64> = None;
        let mut i = 0;
        while i < events.len() {
            let t_next = events[i].ts_exch;
            if let Some(p) = margin_ts {
                // the data may jump over the 07:00-14:30 window (night-only data, or the
                // gap between sessions): file the offset when it would really have happened
                let mut from = p;
                if self.cfg.offset && !self.pending() && self.open_units() > 0 {
                    let tau = Self::next_offset_time(p.max(self.last_fill + self.cfg.offset_lag));
                    if tau < t_next {
                        self.integrate_margin(p, tau);
                        self.offset_now();
                        from = tau;
                    }
                }
                self.integrate_margin(from, t_next);
            }
            margin_ts = Some(t_next);
            // Events with the same timestamp form one market state (a polled snapshot, or
            // simultaneous exchange updates). Apply all of them before looking for signals:
            // comparing a new TX book with the previous poll's MTX book manufactures
            // opportunities that never existed at any single instant.
            let t = events[i].ts_exch;
            let j = i + events[i..].iter().take_while(|e| e.ts_exch == t).count();
            if let Some(p) = prev_ts {
                let gap = t - p;
                if gap > 0 && gap < 60_000_000_000 {
                    self.res.hours += gap as f64 / 3.6e12;
                }
            }
            prev_ts = Some(t);
            // orders that reach the exchange before this state see the previous books
            self.run_due(t, false);
            let mut touched: Vec<String> = Vec::new();
            for e in &events[i..j] {
                let Some((p, m)) = md::split_sym(&e.sym) else { continue };
                if (p != sp && p != bp) || e.kind != Kind::Book {
                    continue;
                }
                if e.bid[0].0 <= 0.0 || e.ask[0].0 <= 0.0 {
                    continue; // one-sided / empty book (pre-open, limit) is unusable
                }
                self.books.insert(e.sym.clone(), Book { bid: e.bid, ask: e.ask, ts: t });
                if !touched.iter().any(|x| x == m) {
                    touched.push(m.to_string());
                }
                self.retry_working(&e.sym, t);
            }
            if !touched.is_empty() {
                self.run_due(t, true);
                self.try_offset(t);
                self.res.max_open_units = self.res.max_open_units.max(self.open_units());
                for m in touched {
                    self.detect(&m, t);
                    self.run_due(t, true); // latency 0: executes against this same state
                }
            }
            i = j;
        }
        // drain: anything still scheduled executes against the last books
        while let Some(Due(t, _, a)) = self.queue.pop() {
            self.run_action(t, a);
        }
        // units still open are offset at the next filing window; their margin stays tied
        // up until then (a night-session unit waits for 07:00)
        if let Some(last) = margin_ts {
            if self.cfg.offset && self.open_units() > 0 && self.working.is_empty() {
                let tau = Self::next_offset_time(last.max(self.last_fill + self.cfg.offset_lag));
                self.integrate_margin(last, tau);
                self.offset_now();
            }
        }
        self.res.peak_margin = self.res.max_open_units as f64 * self.margin_per_unit();
        // end of data: matched units are locked (zero net exposure). Without offset they
        // pay settlement costs; unfilled residual lots are valued at mid minus one side cost.
        let mut resid = 0;
        let pos: Vec<(String, i64)> = self.pos.iter().map(|(k, v)| (k.clone(), *v)).collect();
        let months: std::collections::BTreeSet<String> = pos.iter().filter_map(|(s, _)| md::split_sym(s).map(|x| x.1.to_string())).collect();
        for m in months {
            let s = format!("{sp}{m}");
            let b = format!("{bp}{m}");
            let (ps, pb) = (*self.pos.get(&s).unwrap_or(&0), *self.pos.get(&b).unwrap_or(&0));
            let k = if ps.signum() * pb.signum() < 0 { (ps.abs() / self.cfg.ns).min(pb.abs() / self.cfg.nb) } else { 0 };
            let (rs, rb) = (ps - ps.signum() * k * self.cfg.ns, pb - pb.signum() * k * self.cfg.nb);
            for (sym, q, matched) in [(&s, rs, k * self.cfg.ns), (&b, rb, k * self.cfg.nb)] {
                let Some(book) = self.books.get(sym) else { continue };
                let p = prod_of(sym).unwrap();
                let mid = (book.bid[0].0 + book.ask[0].0) / 2.0;
                if !self.cfg.offset && matched > 0 {
                    let c = self.cm.settle(p, mid) * matched as f64;
                    self.res.pnl -= c;
                    self.res.costs += c;
                }
                if q != 0 {
                    resid += q.abs();
                    let c = self.cm.side(p, mid) * q.abs() as f64;
                    self.res.pnl += q as f64 * mid * p.multiplier() - c;
                    self.res.costs += c;
                }
            }
        }
        self.res.residual_lots_end = resid;
        self.res.units_matched = self.attempts.iter().map(|a| a.log.units_matched).sum();
        self.res.legged_attempts = self.attempts.iter().filter(|a| a.log.legged).count() as u64;
        (self.res, self.attempts.into_iter().map(|a| a.log).collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn book(ts: i64, sym: &str, bid: f64, bsz: i64, ask: f64, asz: i64) -> MdEvent {
        // one level per side keeps the arithmetic of the tests exact
        let mut b = [(0.0, 0); LV];
        let mut a = [(0.0, 0); LV];
        b[0] = (bid, bsz);
        a[0] = (ask, asz);
        MdEvent::book(ts, ts, "test", sym, b, a)
    }

    fn cfg(latency_ms: i64, policy: Policy) -> HfCfg {
        HfCfg {
            small: Product::TMF,
            big: Product::TX,
            ns: 20,
            nb: 1,
            latency: latency_ms * 1_000_000,
            policy,
            cost: CostScenario::Low,
            offset: true,
            offset_lag: 60_000_000_000,
            capital: 1e8,
            margin_one_side: false,
            max_age: 5_000_000_000,
            consume_ttl: 1_000_000_000,
            qmax: 5,
        }
    }

    const MS: i64 = 1_000_000;

    /// A stale TMF bid 10 pts above the TX ask that persists past the latency is captured
    /// exactly: P&L = 10 pts x 200 NTD - entry costs, and the unit is offset in the window.
    #[test]
    fn captures_persistent_dislocation_and_offsets() {
        let t0 = md::taipei_to_ns(20261202, "09:00:00").unwrap();
        let ev = vec![
            book(t0, "TX202612", 41_000.0, 5, 41_001.0, 5),
            book(t0 + MS, "TMF202612", 41_011.0, 20, 41_012.0, 20),
            book(t0 + 200 * MS, "TX202612", 41_000.0, 5, 41_001.0, 5),
            book(t0 + 120_000 * MS, "TX202612", 41_000.0, 5, 41_001.0, 5),
        ];
        let c = cfg(50, Policy::Both);
        let (r, log) = Sim::new(&c).run(&ev);
        assert_eq!(r.units_matched, 1, "{r:?}");
        let cm = CostModel::scenario(CostScenario::Low);
        let cost = 20.0 * cm.side(Product::TMF, 41_011.0) + cm.side(Product::TX, 41_001.0);
        assert!((r.pnl - (10.0 * 200.0 - cost)).abs() < 1e-6, "pnl {} vs {}", r.pnl, 10.0 * 200.0 - cost);
        assert_eq!(r.offset_units, 1);
        assert_eq!(log.len(), 1);
    }

    /// If the TMF quote is gone before the order arrives, Both legs one side: the TX leg is
    /// filled alone and must be unwound at market, so the attempt loses money.
    #[test]
    fn vanishing_quote_leaves_a_leg() {
        let t0 = md::taipei_to_ns(20261202, "09:00:00").unwrap();
        let ev = vec![
            book(t0, "TX202612", 41_000.0, 5, 41_001.0, 5),
            book(t0 + MS, "TMF202612", 41_011.0, 40, 41_012.0, 40),
            book(t0 + 10 * MS, "TMF202612", 41_000.0, 40, 41_001.0, 40), // repriced
            book(t0 + 300 * MS, "TX202612", 41_000.0, 5, 41_001.0, 5),
        ];
        let (r, log) = Sim::new(&cfg(50, Policy::Both)).run(&ev);
        assert_eq!(r.units_matched, 0);
        assert!(log[0].legged);
        assert!(r.pnl < 0.0);
        // TMF-first policy simply misses: no fill, no loss
        let (r2, _) = Sim::new(&cfg(50, Policy::SmallFirst)).run(&ev);
        assert_eq!(r2.pnl, 0.0);
    }

    /// Offset timing: a Friday-night fill waits for Monday 07:00; a day-session fill at 10:00
    /// is offset after the lag the same day.
    #[test]
    fn offset_window_timing() {
        let fri_night = md::taipei_to_ns(20261204, "22:00:00").unwrap(); // 2026-12-04 is a Friday
        assert_eq!(Sim::next_offset_time(fri_night), md::taipei_to_ns(20261207, "07:00:00").unwrap());
        let day = md::taipei_to_ns(20261203, "10:00:00").unwrap();
        assert_eq!(Sim::next_offset_time(day), day);
        let late = md::taipei_to_ns(20261203, "14:31:00").unwrap();
        assert_eq!(Sim::next_offset_time(late), md::taipei_to_ns(20261204, "07:00:00").unwrap());
    }

    /// A night unit with no further data is offset at 07:00 and its margin is counted until then.
    #[test]
    fn night_unit_margin_until_morning() {
        let t0 = md::taipei_to_ns(20261202, "22:00:00").unwrap();
        let ev = vec![
            book(t0, "TX202612", 41_000.0, 5, 41_001.0, 5),
            book(t0 + MS, "TMF202612", 41_011.0, 20, 41_012.0, 20),
            book(t0 + 2 * MS, "TX202612", 41_000.0, 5, 41_001.0, 5),
        ];
        let (r, _) = Sim::new(&cfg(0, Policy::Both)).run(&ev);
        assert_eq!(r.offset_units, 1);
        let mpu = 701_000.0 + 20.0 * 35_050.0;
        let hours = (md::taipei_to_ns(20261203, "07:00:00").unwrap() - (t0 + MS)) as f64 / 3.6e12;
        assert!((r.margin_ntd_hours - mpu * hours).abs() / (mpu * hours) < 1e-3, "{} vs {}", r.margin_ntd_hours, mpu * hours);
    }

    /// Different delivery months never form an offsettable unit.
    #[test]
    fn month_mismatch_is_ignored() {
        let t0 = md::taipei_to_ns(20261202, "09:00:00").unwrap();
        let ev = vec![book(t0, "TX202612", 41_000.0, 5, 41_001.0, 5), book(t0 + MS, "TMF202701", 41_100.0, 40, 41_101.0, 40)];
        let (r, _) = Sim::new(&cfg(0, Policy::Both)).run(&ev);
        assert_eq!(r.signals, 0);
    }

    /// Capital cap: with margin for one unit only, a second signal is blocked until offset.
    #[test]
    fn capital_blocks_second_unit() {
        let t0 = md::taipei_to_ns(20261202, "20:00:00").unwrap(); // night: no offset window
        let mut c = cfg(0, Policy::Both);
        c.capital = 1.5 * (701_000.0 + 20.0 * 35_050.0);
        c.qmax = 1;
        let ev = vec![
            book(t0, "TX202612", 41_000.0, 5, 41_001.0, 5),
            book(t0 + MS, "TMF202612", 41_011.0, 40, 41_012.0, 40),
            book(t0 + 2 * MS, "TMF202612", 41_011.0, 40, 41_012.0, 40),
            book(t0 + 3 * MS, "TX202612", 41_000.0, 5, 41_001.0, 5),
        ];
        let (r, _) = Sim::new(&c).run(&ev);
        assert_eq!(r.units_matched, 1);
        assert!(r.blocked_capital >= 1);
        // not during the night; it is offset at the next 07:00 window
        assert_eq!(r.offset_units, 1);
    }
}
