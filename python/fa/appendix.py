"""Regenerates REPORT.md Appendix A from the live MIS recordings (run any time data grows)."""
from __future__ import annotations

import io
import contextlib

import pandas as pd

from fa import mis_analysis, offset_arb, us_index_arb as u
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
    with contextlib.redirect_stdout(io.StringIO()):
        off = offset_arb.main()
    md += ["", "**A1b. 部位互抵模式：五檔深度、延遲與部分成交下的實際結果（TX/MTX/TMF，NTD）**", "",
           "觀察到的機會 = 在某次快照中，以五檔 VWAP 計算、扣除進場成本後仍為正；"
           "實際結果 = 以 IOC 限價單在「延遲後第一個快照」成交，未配對的口數在下一快照以市價平倉。"
           "每段連續機會只計一次。執行方式：both = 兩腿同時送 IOC；small/big = 先送小（大）契約那一腿的 IOC，"
           "成交多少再於下一快照以市價對沖另一腿。延遲 0 是理想上界（用看到機會的同一個快照成交）。", ""]
    if off is not None and not off.empty:
        md += ["| 配對 | 盤別 | 成本 | 互抵 | 延遲（秒） | 執行 | 機會段數 | 訊號單位 | 成交單位 | 單腿成交 | 觀察到的淨利 | 實際淨利 |",
               "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        off = off[(off.latency_s == 0) & (off.policy == "both") | (off.latency_s > 0)]
        for r in off.sort_values(["pair", "night", "scen", "offset", "latency_s", "policy"]).itertuples():
            pol = {"both": "both", "small_first": "small", "big_first": "big"}[r.policy] if r.latency_s > 0 else "—"
            md.append(f"| {r.pair} | {'夜' if r.night else '日'} | {r.scen} | {'是' if r.offset else '否'} | {r.latency_s:g} | {pol} | "
                      f"{r.episodes} | {r.units_signalled} | {r.units_filled} | {r.legged} | {r.obs_edge:,.0f} | {r.pnl:,.0f} |")
        md += ["", f"涵蓋時數：夜盤 {off[off.night].hours.max() if off.night.any() else 0:.1f} 小時、"
               f"日盤 {off[~off.night].hours.max() if (~off.night).any() else 0:.1f} 小時。未列出的組合代表完全沒有機會。"]
    else:
        md += ["（目前資料中沒有任何扣除進場成本後為正的機會。）"]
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
