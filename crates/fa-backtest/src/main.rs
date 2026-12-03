//! fa-backtest — tick-replay research engine (simulation only; there is no order routing code).
//!
//!   fa-backtest grid --spec configs.json --out reports/inter   # run many configs in parallel
//!   fa-backtest bars --secs 60 --out data/processed/bars_60s.csv
//!
//! Walk-forward parameter selection is done in Python from the per-day output of `grid`,
//! so that selection uses only past days (see python/fa/walkforward.py).

mod data;
mod dbnconv;
mod engine;
mod hf;

use anyhow::Result;
use clap::{Parser, Subcommand};
use engine::{run, Config, DayResult, Engine, State};
use fa_core::Product;
use rayon::prelude::*;
use std::collections::BTreeSet;
use std::io::Write;
use std::path::PathBuf;

#[derive(Parser)]
struct Cli {
    #[arg(long, default_value = "data/raw/taifex_ticks")]
    ticks: PathBuf,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    Grid {
        #[arg(long)]
        spec: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    /// Walk-forward with one continuous OOS path per family: parameters chosen on the trailing
    /// `train` days (each candidate run from flat), then traded on the next `test` days with the
    /// engine state (positions, pending hedges) carried across window boundaries. A window with
    /// no positive candidate liquidates any open position and stays flat.
    Wf {
        #[arg(long)]
        spec: PathBuf,
        #[arg(long)]
        out: PathBuf,
        #[arg(long)]
        family_fields: usize,
        #[arg(long, default_value_t = 10)]
        train: usize,
        #[arg(long, default_value_t = 5)]
        test: usize,
    },
    /// Event-driven TX/MTX/TMF offset-arbitrage simulation on normalized events (fa_core::md)
    Hf {
        /// directory with normalized event CSVs (searched recursively)
        #[arg(long)]
        events: PathBuf,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value = "0,20,50,100,200,500,1000")]
        latencies_ms: String,
        #[arg(long, default_value_t = 3_000_000.0)]
        capital: f64,
        /// count margin on one leg of a hedged unit instead of both (to be confirmed with the broker)
        #[arg(long)]
        margin_one_side: bool,
        #[arg(long, default_value_t = 5_000)]
        max_age_ms: i64,
        /// taifex: TX/MTX/TMF with and without 部位互抵; cme: ES/MES and NQ/MNQ held to expiry
        #[arg(long, default_value = "taifex")]
        market: String,
        /// only use event files whose name is <session>.csv (day / night); empty = all
        #[arg(long, default_value = "")]
        session: String,
    },
    /// Convert Databento MBP-1 DBN files (one symbol per file) to normalized events
    DbnToMd {
        #[arg(long, default_value = "data/raw/databento")]
        input: PathBuf,
        #[arg(long, default_value = "data/md/databento")]
        out: PathBuf,
    },
    Bars {
        #[arg(long, default_value_t = 60)]
        secs: i64,
        #[arg(long, default_value = "TX,MTX,TMF,SPF,UNF,UDF,SXF")]
        products: String,
        #[arg(long)]
        out: PathBuf,
        /// also dump exchange calendar-spread trades to this file
        #[arg(long)]
        spreads_out: Option<PathBuf>,
    },
}

fn grid(ticks: &PathBuf, spec: &PathBuf, out: &PathBuf) -> Result<()> {
    let cfgs: Vec<Config> = serde_json::from_slice(&std::fs::read(spec)?)?;
    let prods: BTreeSet<Product> = cfgs.iter().flat_map(|c| [c.a.0, c.b.0]).collect();
    let t0 = std::time::Instant::now();
    let days = data::load(ticks, &prods.into_iter().collect::<Vec<_>>())?;
    eprintln!("loaded {} days in {:.1}s; running {} configs", days.len(), t0.elapsed().as_secs_f64(), cfgs.len());
    let results: Vec<_> = cfgs.par_iter().map(|c| (c, run(c, &days))).collect();
    std::fs::create_dir_all(out)?;
    let mut fd = std::fs::File::create(out.join("daily.csv"))?;
    writeln!(fd, "id,date,pnl,costs,fills,units_traded,max_abs_units,end_units,min_intraday_eq,signals,offset_units")?;
    let mut fs = std::fs::File::create(out.join("summary.csv"))?;
    writeln!(fs, "id,days,net,costs,units_traded,mean_daily,sd_daily,sharpe_ann,max_dd,margin_per_unit,max_units,ann_return_on_margin")?;
    for (c, (rows, mpu)) in &results {
        let mut cum: f64 = 0.0;
        let mut peak: f64 = 0.0;
        let mut mdd: f64 = 0.0;
        for r in rows {
            writeln!(
                fd,
                "{},{},{:.1},{:.1},{},{},{},{},{:.1},{},{}",
                c.id, r.date, r.pnl, r.costs, r.fills, r.units_traded, r.max_abs_units, r.end_units, r.min_intraday_eq, r.signals, r.offset_units
            )?;
            mdd = mdd.min(cum + r.min_intraday_eq - peak);
            cum += r.pnl;
            peak = peak.max(cum);
            mdd = mdd.min(cum - peak);
        }
        let n = rows.len().max(1) as f64;
        let mean = cum / n;
        let sd = (rows.iter().map(|r| (r.pnl - mean).powi(2)).sum::<f64>() / (n - 1.0).max(1.0)).sqrt();
        let sharpe = if sd > 0.0 { mean / sd * 250f64.sqrt() } else { 0.0 };
        let costs: f64 = rows.iter().map(|r| r.costs).sum();
        let units: u32 = rows.iter().map(|r| r.units_traded).sum();
        let cap = mpu * c.max_units as f64;
        writeln!(
            fs,
            "{},{},{:.0},{:.0},{},{:.1},{:.1},{:.2},{:.0},{:.0},{},{:.4}",
            c.id, rows.len(), cum, costs, units, mean, sd, sharpe, mdd, mpu, c.max_units, mean * 250.0 / cap
        )?;
    }
    eprintln!("done in {:.1}s", t0.elapsed().as_secs_f64());
    Ok(())
}

fn csv_files(dir: &std::path::Path, out: &mut Vec<PathBuf>) -> Result<()> {
    for e in std::fs::read_dir(dir)? {
        let p = e?.path();
        if p.is_dir() {
            csv_files(&p, out)?;
        } else if p.extension().map_or(false, |x| x == "csv") {
            out.push(p);
        }
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn hf_grid(events: &PathBuf, out: &PathBuf, lats: &str, capital: f64, one_side: bool, max_age_ms: i64, market: &str, session: &str) -> Result<()> {
    use fa_core::CostScenario;
    use hf::{HfCfg, Policy, Sim};
    let mut files = Vec::new();
    csv_files(events, &mut files)?;
    if !session.is_empty() {
        files.retain(|f| f.file_name().map_or(false, |n| n == format!("{session}.csv").as_str()));
    }
    files.sort();
    anyhow::ensure!(!files.is_empty(), "no event files for session {session:?} under {}", events.display());
    let ev = fa_core::md::read_files(&files)?;
    let srcs: BTreeSet<&str> = ev.iter().map(|e| e.src.as_str()).collect();
    eprintln!("hf: {} events from {} files, sources {:?}", ev.len(), files.len(), srcs);
    let (pairs, offsets): (Vec<(Product, Product, i64, i64)>, Vec<bool>) = match market {
        "taifex" => (vec![(Product::MTX, Product::TX, 4, 1), (Product::TMF, Product::TX, 20, 1), (Product::TMF, Product::MTX, 5, 1)], vec![true, false]),
        // CME has no position offsetting: a locked unit is held to the common final settlement
        "cme" => (vec![(Product::MES, Product::ES, 10, 1), (Product::MNQ, Product::NQ, 10, 1)], vec![false]),
        m => anyhow::bail!("unknown market {m}"),
    };
    let mut cfgs = Vec::new();
    for &(small, big, ns, nb) in &pairs {
        for l in lats.split(',') {
            let l: i64 = l.trim().parse()?;
            for policy in [Policy::Both, Policy::SmallFirst, Policy::BigFirst] {
                for cost in [CostScenario::Low, CostScenario::Base, CostScenario::High] {
                    for &offset in &offsets {
                        cfgs.push(HfCfg {
                            small, big, ns, nb, latency: l * 1_000_000, policy, cost, offset,
                            offset_lag: 60_000_000_000, capital, margin_one_side: one_side,
                            max_age: max_age_ms * 1_000_000, consume_ttl: 1_000_000_000, qmax: 10,
                        });
                    }
                }
            }
        }
    }
    let results: Vec<_> = cfgs.par_iter().map(|c| (c, Sim::new(c).run(&ev))).collect();
    std::fs::create_dir_all(out)?;
    let mut f = std::fs::File::create(out.join("hf_summary.csv"))?;
    writeln!(f, "pair,latency_ms,policy,cost,offset,capital,margin_one_side,hours,signals,blocked_capital,units_signalled,units_matched,legged_attempts,observed_edge,pnl,costs,offset_units,max_open_units,residual_lots_end,margin_ntd_hours,peak_margin,session,sources")?;
    let mut g = std::fs::File::create(out.join("hf_attempts.csv"))?;
    writeln!(g, "pair,latency_ms,policy,cost,offset,t_signal,month,dir,q,observed_net,units_matched,legged,cash,costs,pnl")?;
    let src = srcs.into_iter().collect::<Vec<_>>().join("+");
    for (c, (r, log)) in &results {
        let pair = format!("{}/{}", c.small.code(), c.big.code());
        let (lat, pol, cost) = (c.latency / 1_000_000, format!("{:?}", c.policy), format!("{:?}", c.cost));
        writeln!(f, "{pair},{lat},{pol},{cost},{},{capital},{one_side},{:.3},{},{},{},{},{},{:.1},{:.1},{:.1},{},{},{},{:.0},{:.0},{},{src}",
            c.offset, r.hours, r.signals, r.blocked_capital, r.units_signalled, r.units_matched, r.legged_attempts,
            r.observed_edge, r.pnl, r.costs, r.offset_units, r.max_open_units, r.residual_lots_end, r.margin_ntd_hours, r.peak_margin,
            if session.is_empty() { "all" } else { session })?;
        for a in log {
            writeln!(g, "{pair},{lat},{pol},{cost},{},{},{},{},{},{:.1},{},{},{:.1},{:.1},{:.1}", c.offset, a.t_signal, a.month, a.dir, a.q,
                a.observed_net, a.units_matched, a.legged, a.cash, a.costs, a.cash - a.costs)?;
        }
    }
    eprintln!("hf: {} configs -> {}", results.len(), out.display());
    Ok(())
}

fn family_of(id: &str, n: usize) -> (String, String) {
    let parts: Vec<&str> = id.split('|').collect();
    (parts[..n].join("|"), parts[n..].join("|"))
}

fn wf(ticks: &PathBuf, spec: &PathBuf, out: &PathBuf, ff: usize, train: usize, test: usize) -> Result<()> {
    let cfgs: Vec<Config> = serde_json::from_slice(&std::fs::read(spec)?)?;
    let prods: BTreeSet<Product> = cfgs.iter().flat_map(|c| [c.a.0, c.b.0]).collect();
    let all_days = data::load(ticks, &prods.into_iter().collect::<Vec<_>>())?;
    let mut fams: std::collections::BTreeMap<String, Vec<&Config>> = Default::default();
    for c in &cfgs {
        fams.entry(family_of(&c.id, ff).0).or_default().push(c);
    }
    let rows: Vec<Vec<(String, u32, String, DayResult, i64, i64)>> = fams
        .par_iter()
        .map(|(fam, cs)| {
            let c0 = cs[0];
            let days: Vec<&data::Day> = all_days.iter().filter(|d| !d.leg(c0.a).is_empty() && !d.leg(c0.b).is_empty()).collect();
            let mut st = State::new(c0);
            let mut prev: Option<&Config> = None;
            let mut out = Vec::new();
            let mut i = train;
            while i < days.len() {
                // selection on the training window, each candidate from flat, marked to market
                let mut best: Option<(&Config, f64)> = None;
                for c in cs {
                    let eng = Engine::new(c);
                    let mut s2 = State::new(c);
                    let pnl: f64 = days[i - train..i].iter().map(|d| eng.run_day(d, &mut s2).pnl).sum();
                    if best.map_or(true, |(_, b)| pnl > b) {
                        best = Some((c, pnl));
                    }
                }
                let chosen = best.filter(|&(_, p)| p > 0.0).map(|(c, _)| c);
                if chosen.map(|c| &c.id) != prev.map(|c| &c.id) {
                    st.clear_quotes();
                }
                for (j, d) in days[i..(i + test).min(days.len())].iter().enumerate() {
                    let r = match chosen {
                        Some(c) => Engine::new(c).run_day(d, &mut st),
                        None => {
                            let mut r = DayResult { date: d.date, ..Default::default() };
                            if j == 0 && !st.is_flat() {
                                Engine::new(prev.unwrap_or(c0)).liquidate(&mut st, &mut r);
                            }
                            r
                        }
                    };
                    let param = chosen.map(|c| family_of(&c.id, ff).1).unwrap_or_else(|| "flat".into());
                    out.push((fam.clone(), d.date, param, r, st.pos[0], st.pos[1]));
                }
                prev = chosen.or(prev);
                i += test;
            }
            out
        })
        .collect();
    std::fs::create_dir_all(out)?;
    let mut f = std::fs::File::create(out.join("wf_daily.csv"))?;
    writeln!(f, "family,date,param,pnl,costs,fills,units_traded,offset_units,end_units,pos_a,pos_b")?;
    for r in rows.iter().flatten() {
        let (fam, date, param, d, pa, pb) = r;
        writeln!(f, "{fam},{date},{param},{:.1},{:.1},{},{},{},{},{pa},{pb}", d.pnl, d.costs, d.fills, d.units_traded, d.offset_units, d.end_units)?;
    }
    eprintln!("wf: {} families", fams.len());
    Ok(())
}

fn bars(ticks: &PathBuf, secs: i64, products: &str, out: &PathBuf, spreads_out: &Option<PathBuf>) -> Result<()> {
    let prods: Vec<Product> = products.split(',').filter_map(Product::from_code).collect();
    let days = data::load(ticks, &prods)?;
    let mut f = std::io::BufWriter::new(std::fs::File::create(out)?);
    writeln!(f, "trade_date,ts,prod,leg,exp,open,high,low,close,lots,n")?;
    for d in &days {
        let mut keys: Vec<_> = d.legs.keys().copied().collect();
        keys.sort();
        for k in keys {
            let exp = if k.1 == 0 { d.exps[&k.0].0 } else { d.exps[&k.0].1 };
            let tr = d.leg(k);
            let mut i = 0;
            while i < tr.len() {
                let b = tr[i].ts.div_euclid(secs) * secs;
                let (mut o, mut h, mut l, mut c, mut v, mut n) = (tr[i].px, tr[i].px, tr[i].px, tr[i].px, 0u64, 0u32);
                while i < tr.len() && tr[i].ts.div_euclid(secs) * secs == b {
                    let p = tr[i].px;
                    if n == 0 {
                        o = p;
                    }
                    h = h.max(p);
                    l = l.min(p);
                    c = p;
                    v += tr[i].lots as u64;
                    n += 1;
                    i += 1;
                }
                writeln!(f, "{},{},{},{},{},{},{},{},{},{},{}", d.date, b, k.0.code(), k.1, exp, o, h, l, c, v, n)?;
            }
        }
    }
    if let Some(p) = spreads_out {
        let mut g = std::io::BufWriter::new(std::fs::File::create(p)?);
        writeln!(g, "trade_date,ts,prod,exp,exp2,px,near_px,far_px,lots")?;
        for d in &days {
            for t in &d.spread_trades {
                writeln!(g, "{},{},{},{},{},{},{},{},{}", d.date, t.ts, t.prod.code(), t.exp, t.exp2, t.px, t.near_px, t.far_px, t.lots)?;
            }
        }
    }
    Ok(())
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    match &cli.cmd {
        Cmd::Grid { spec, out } => grid(&cli.ticks, spec, out),
        Cmd::Wf { spec, out, family_fields, train, test } => wf(&cli.ticks, spec, out, *family_fields, *train, *test),
        Cmd::Hf { events, out, latencies_ms, capital, margin_one_side, max_age_ms, market, session } => {
            hf_grid(events, out, latencies_ms, *capital, *margin_one_side, *max_age_ms, market, session)
        }
        Cmd::DbnToMd { input, out } => {
            for e in std::fs::read_dir(input)? {
                let p = e?.path();
                let name = p.file_name().unwrap().to_string_lossy().to_string();
                if !(name.ends_with(".dbn") || name.ends_with(".dbn.zst")) {
                    continue;
                }
                let ev = dbnconv::file_to_md(&p)?;
                std::fs::create_dir_all(out)?;
                let dest = out.join(name.trim_end_matches(".zst").trim_end_matches(".dbn").to_string() + ".csv");
                let mut w = std::io::BufWriter::new(std::fs::File::create(&dest)?);
                writeln!(w, "{}", fa_core::md::HEADER)?;
                for x in &ev {
                    x.write_csv(&mut w)?;
                }
                eprintln!("[dbn-to-md] {} -> {} ({} events)", p.display(), dest.display(), ev.len());
            }
            Ok(())
        }
        Cmd::Bars { secs, products, out, spreads_out } => bars(&cli.ticks, *secs, products, out, spreads_out),
    }
}
