//! fa-backtest — tick-replay research engine (simulation only; there is no order routing code).
//!
//!   fa-backtest grid --spec configs.json --out reports/inter   # run many configs in parallel
//!   fa-backtest bars --secs 60 --out data/processed/bars_60s.csv
//!
//! Walk-forward parameter selection is done in Python from the per-day output of `grid`,
//! so that selection uses only past days (see python/fa/walkforward.py).

mod data;
mod engine;

use anyhow::Result;
use clap::{Parser, Subcommand};
use engine::{run, Config};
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
    writeln!(fd, "id,date,pnl,costs,fills,units_traded,max_abs_units,end_units,min_intraday_eq,signals")?;
    let mut fs = std::fs::File::create(out.join("summary.csv"))?;
    writeln!(fs, "id,days,net,costs,units_traded,mean_daily,sd_daily,sharpe_ann,max_dd,margin_per_unit,max_units,ann_return_on_margin")?;
    for (c, (rows, mpu)) in &results {
        let mut cum: f64 = 0.0;
        let mut peak: f64 = 0.0;
        let mut mdd: f64 = 0.0;
        for r in rows {
            writeln!(
                fd,
                "{},{},{:.1},{:.1},{},{},{},{},{:.1},{}",
                c.id, r.date, r.pnl, r.costs, r.fills, r.units_traded, r.max_abs_units, r.end_units, r.min_intraday_eq, r.signals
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
        Cmd::Bars { secs, products, out, spreads_out } => bars(&cli.ticks, *secs, products, out, spreads_out),
    }
}
