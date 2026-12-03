"""Regenerates REPORT.md Appendix A from the live MIS recordings (run any time data grows)."""
from __future__ import annotations

import io
import contextlib

import pandas as pd

from fa import mis_analysis, us_index_arb as u
from fa.data import ROOT

MARK = "## 附錄 A：即時五檔結果（執行時自動更新）"


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        mis_analysis.main()
    inter = pd.read_csv(ROOT / "reports" / "mis" / "executable_inter.csv")
    fx = u.usdtwd()
    rows = [r[0] for p in u.PAIRS if (r := u.mis_quotes_vs_cme(p, fx))]
    us = pd.DataFrame(rows)
    us.to_csv(u.OUT / "mis_summary.csv", index=False)
    mis = pd.read_csv(ROOT / "reports" / "mis" / "spreads.csv")
    span = ""
    try:
        from fa.data import load_mis
        m = load_mis()
        span = f"{m['ts'].min()} → {m['ts'].max()}（{m.height:,} 筆快照）"
    except Exception:  # noqa: BLE001
        pass
    md = [MARK, "", f"資料範圍：{span}", "",
          "**A1. TX/MTX/TMF 同一次輪詢下的可成交價差（點）**", "",
          "| 配對 | 盤別 | 輪詢數 | 可成交價差最大值 | 第 99 百分位 | 價差 >0 比例 | 來回成本 | 超過成本比例 |",
          "|---|---|---|---|---|---|---|---|"]
    for r in inter.itertuples():
        md.append(f"| {r.pair} | {r.session} | {r.polls:,} | {r.exec_edge_max:.1f} | {r.exec_edge_p99:.1f} | "
                  f"{r.frac_edge_gt0:.1%} | {r.roundtrip_cost_pts:.2f} | {r.frac_edge_gt_cost:.2%} |")
    md += ["", "**A2. 期交所美股期貨即時報價 vs CME 1 分鐘線（吃單收斂套利，需對前一分鐘與當分鐘 CME 收盤都成立）**", "",
           "| 商品 | 分鐘數 | 報價寬度中位數 | 報價變寬分鐘比例 | 中價基差標準差（正常報價） | 中價基差標準差（全部） | 全部成本（點） | 扣成本後最佳可成交價差 | 機會分鐘數 |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in us.itertuples():
        md.append(f"| {r.prod} | {r.minutes} | {r.spread_med:.2f} | {r.frac_wide:.0%} | {r.mid_basis_sd_normal:.2f} | "
                  f"{r.mid_basis_sd:.2f} | {r.cost_pts:.2f} | {r.edge_max:.2f} | {r.n_edge_pos} |")
    md += ["", "「報價變寬」指買賣價差超過中位數兩倍的分鐘。美股開盤（台北 22:30）前後，造市商把報價拉寬到"
           "數十至數百點，此時中價沒有意義，會把「全部」標準差灌大；正常報價分鐘的基差其實很穩定。"
           "最可能出現套利的時段，正好是期交所報價最寬、最無法成交的時段。"]
    md += ["", "**A1b. 部位互抵：事件驅動模擬（Rust `fa-backtest hf`，low 成本，NTD）**", "",
           "資料來源與時數見表下。每次訊號以五檔 VWAP 計算扣除進場成本後的淨利；委託在「訊號時間 + 延遲」"
           "碰到當時的委託簿。both = 兩腿同時送 IOC；small/big = 先送小（大）契約那一腿的 IOC，"
           "成交多少再以市價對沖另一腿，深度不足時剩餘量在之後的報價繼續成交。資金上限 300 萬元，兩腿都計保證金。"
           "日盤部位在 14:30 前可當天互抵；夜盤部位要等隔天 07:00 後才能互抵（週五夜盤等到週一）。**MIS 快照間隔約 0.5 秒，所以 0–200 毫秒的結果相同，不代表真實的毫秒延遲。**", ""]
    for sess, name in (("day", "日盤"), ("night", "夜盤")):
        hf = ROOT / "reports" / f"hf_mis_{sess}" / "hf_summary.csv"
        if not hf.exists():
            continue
        h = pd.read_csv(hf)
        h = h[(h.cost == "Low") & h.offset & h.latency_ms.isin([0, 200, 500, 1000])]
        if h.empty or h.hours.iloc[0] <= 0:
            continue
        md += ["", f"*{name}*（{h.hours.iloc[0]:.1f} 小時）", "",
               "| 配對 | 延遲（毫秒） | 執行 | 訊號 | 資金不足而放棄 | 成交單位 | 單腿成交 | 觀察到的淨利 | 實際淨利 | 保證金占用（萬元·時） |",
               "|---|---|---|---|---|---|---|---|---|---|"]
        for r in h.sort_values(["pair", "latency_ms", "policy"]).itertuples():
            pol = {"Both": "both", "SmallFirst": "small", "BigFirst": "big"}[r.policy]
            md.append(f"| {r.pair} | {r.latency_ms} | {pol} | {r.signals} | {r.blocked_capital} | {r.units_matched} | "
                      f"{r.legged_attempts} | {r.observed_edge:,.0f} | {r.pnl:,.0f} | {r.margin_ntd_hours / 1e4:,.0f} |")
    md += ["", "完整結果（含不互抵、base/high 成本、單邊保證金）見 `reports/hf_mis_{day,night}*/`。"]
    md += ["", "**A3. 買賣價差（中位數，點）**", "", "| 合約 | 夜盤 | 快照數 | 價差中位數 | 第 90 百分位 | 買量中位數 | 賣量中位數 |",
           "|---|---|---|---|---|---|---|"]
    for r in mis.itertuples():
        md.append(f"| {r.symbol} | {'是' if r.night else '否'} | {r.n:,} | {r.spread_med:g} | {r.spread_p90:g} | "
                  f"{r.bid_sz_med:g} | {r.ask_sz_med:g} |")
    rep = ROOT / "reports" / "REPORT.md"
    text = rep.read_text()
    text = text[: text.index(MARK)] + "\n".join(md) + "\n"
    rep.write_text(text)
    print("\n".join(md))


if __name__ == "__main__":
    main()
