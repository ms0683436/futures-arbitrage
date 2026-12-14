# 交接：改在自己的電腦上執行

研究內容與結論在 `reports/REPORT.md`，程式說明在 `README.md`。這份文件只記錄「從雲端搬到本機」後要做的事與目前進度。全程只用行情與模擬，**禁止實際下單**。

## 最新狀態（2026-12-14）：判準不通過，已停止錄製

- 第 4 節的計畫已做完：歷史回補 31 個交易日、Shioaji 毫秒五檔錄了日盤 3 盤、夜盤 3 盤。延遲 20 毫秒以上幾乎全部虧損，事前判準（100 毫秒、base 成本為正）不通過。結果寫在 REPORT §0 與 §7.2。
- 長期錄製已停止，也不再往前回補到 2024-07-29。剩下沒排除的是「掛單排隊再對沖」與「主機代管」，都要另外立題。
- 錄到的資料只在本機，不在 git：`data/md/shioaji/`（毫秒五檔，**無法重新下載**，建議備份）、`data/md/shioaji_hist/`（歷史 Tick，可重抓但受每日流量限制）、`data/live/`（同時段的 MIS）。
- Rust 已裝在 WSL（`~/.cargo/bin`），`cargo build --release` 會建 `fa-collector` 與 `fa-backtest`。Windows 端沒有 Rust。
- 要重新錄製時，在 WSL 的專案根目錄執行：
  ```
  export PATH="$PWD/.venv/bin:$HOME/.cargo/bin:$PATH"; bash scripts/collect_live.sh
  ```
  - 交易時段 3 分鐘沒有 Shioaji 資料就會重啟 Shioaji 伺服器（遇過本機連線還在、上游已斷的情況）。
  - 收集器重啟時會先刪掉 CSV 最後不完整的一行，關機或強制停止不會弄壞檔案。
  - `.env` 用 Windows 換行（CRLF）也可以，讀取時會去掉 `\r`。
  - 停止：`pkill -f "[c]ollect_live.sh"; pkill -f "[f]a-collector"; pkill -f "[s]hioaji server start"`。
- 補歷史 Tick：`bash scripts/sj_backfill.sh --start YYYY-MM-DD`，會等到非交易時段才抓，抓完自動跑 `check`、`build`、`scan`。
- 延遲與單腿風險模擬：`cd python && ../.venv/bin/python -m fa.leg_sim --scen low --waits 0,20,50,100,200 --delays 0,10,20,50,100`（→ `reports/leg_sim/`）。事件驅動模擬：`./target/release/fa-backtest hf --events data/md/shioaji --session day --out reports/hf_shioaji_day`（夜盤約 20 分鐘）。
- `logs/shioaji-server.log` 可能含金鑰，不要整份貼出或上傳。

## 目前進度（2026-12-08）

- 互抵套利（TX/MTX/TMF）用 MIS 0.5 秒五檔與 30 天逐筆成交研究過，**兩個時段都還沒有證明有穩定正期望值**（REPORT §3.5）。
- 下一步是 **Shioaji 歷史 Tick 回補**（`python/fa/sj_history.py`）：每筆成交附當下第一檔買賣價，可回補 2024-07-29 以後的資料，先判斷機會多不多，再決定要不要長期錄製五檔（REPORT §7.2 第 0 步）。
- Claude Code 的雲端容器連不上 Shioaji（行情連線用 Solace 協定走 80 埠，容器網路會改壞資料），所以改在本機跑。
- 已建好金鑰（只勾「行情／資料」與「正式環境」）。

## 本機進度（2026-12-09）

- 專案在 Windows 的 `Desktop\projects\futures-arbitrage`。Windows 開著 Smart App Control，會擋 pandas、rshioaji 的未簽章 DLL，所以 **Python 一律在 WSL（Ubuntu）執行**：`.venv` 是在 WSL 裡建的 Linux 環境，第 4 節的 `../.venv/bin/python` 寫法照用。repo 設了 `core.autocrlf=false`，`.sh` 才能在 WSL 跑。
- 正式環境登入成功，R1 = 202612。
- 盤中用 3 次查詢抓了 2026-12-03 三個合約，`check` 通過：歷史 `ts` 是**台北時間當 UTC 存**（wall），每秒成交量相關 0.97–0.99，R1 月份價格 100% 相符；Shioaji 口數比期交所檔多 0.1–0.3%（可能是價差單的單腳）。
- 期交所最新一天的逐筆檔分段發布（先夜盤、收盤後補日盤），雲端留下的 `Daily_2026_12_03.zip` 只有夜盤，已重抓；`check` 也改成只比對檔案裡有的盤別。
- 流量：三個合約一個交易日約 45 MB，每天額度約可補 10 個交易日；從 2024-07-29 補完約需 1–2 個月的每日執行。
- 當時 Rust 尚未安裝，期交所逐筆檔暫時用 Python 重抓（與 `fa-collector taifex-ticks` 同邏輯）；之後已裝在 WSL（見最新狀態）。

## 1. 安裝（只做一次）

需要：Git、[uv](https://docs.astral.sh/uv/)、Rust（`rustup`，Windows 另需 Visual Studio Build Tools 的 C++ 工具）。
`rshioaji` 只支援 Windows x86_64、macOS Apple 晶片、Linux x86_64。

```
git clone https://github.com/ms0683436/futures-arbitrage.git
cd futures-arbitrage
uv venv .venv
uv pip install --python .venv -r python/requirements.txt rshioaji
cargo build --release
```

## 2. 還原雲端留下的資料

把雲端工作階段提供的兩個壓縮檔解壓到專案根目錄（會產生 `data/...`）：

- `fa-data-recordings.zip`：MIS 日盤／夜盤錄製（`data/live`、`data/md`）與 Yahoo、FinMind 快取。**無法重新下載**。
- `fa-data-taifex-ticks.zip`：期交所逐筆檔 2026-10-19 起 32 天。期交所只保留最近 30 個交易日，較舊的已無法重新下載。

之後用 `./target/release/fa-collector taifex-ticks` 補新的逐筆檔（只抓缺的），`scripts/run_all.sh` 可重建 `data/processed`。

## 3. 金鑰

在專案根目錄建立 `.env`（已在 `.gitignore`，不會上傳）：

```
SJ_API_KEY=...
SJ_SEC_KEY=...
```

## 4. 歷史回補與分析

只能在**非交易時段**執行（台北 05:05–08:40、13:50–14:55、週末）：Shioaji 規定盤中最多查 10 次 ticks。期貨每日流量 500 MB，08:00 重置；流量用完會自動停，隔天重跑會接續。

```
cd python
../.venv/bin/python -m fa.sj_history fetch --start 2026-11-01   # Windows: ..\.venv\Scripts\python
../.venv/bin/python -m fa.sj_history check    # 用期交所逐筆檔核對時間戳與交割月份；不通過就停
../.venv/bin/python -m fa.sj_history build
../.venv/bin/python -m fa.sj_history scan     # -> reports/sj_hist/
```

判讀方式（事前定好）：
- 主要看兩腿報價時間差 100 毫秒以內（`fresh_ms = 100`）、`depth_ok` 的事件。
- 成交密集的時段（日盤 TMF/MTX、TMF/TX）扣成本後幾乎沒有機會 → 不必長期錄製。
- 有機會 → 從 2024-07-29 起補完，再錄 1–2 週五檔（`scripts/collect_live.sh`）量出深度與持續時間。
- 結果寫進 REPORT §7.2，並更新摘要。

若登入被拒且提到簽署或測試：依 Shioaji 文件在模擬模式完成登入與下單測試（模擬單，不是真錢；需另建一把有「交易」權限、不勾「正式環境」的臨時金鑰，測完刪除）。

## 5. 不再需要的雲端設定

- Claude Code 雲端 Default 環境的 `SJ_API_KEY`、`SJ_SEC_KEY` 變數：請刪除。
- `.github/workflows/collect.yml`、`scripts/dot_collect.sh`、`scripts/gcp_setup.sh`：其他錄製方式，預設關閉，留著備用。
