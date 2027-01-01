# 工作紀錄 (WORKLOG)

## 2027-01-01

### 完成項目（合規改造、資料補缺與過時檢核清理）
- **美股 ETF 正式授權 API 合規改造**：完全移除 `backend/us_etf_live.py` 中的非官方 Yahoo Finance v8 端點、Stooq CSV 抓取與瀏覽器 `User-Agent` 偽裝（`common.py`、`paper_portfolio_ai.py`、`us_etf_live.py` 統一改採誠實識別 `twfin-research-bot/1.0`）。改接 **Twelve Data 官方 REST API**（`https://api.twelvedata.com/time_series`，以 `Authorization: apikey <TWELVE_DATA_API_KEY>` 驗證），並於 `.github/workflows/deploy_and_update.yml` 傳入 `secrets.TWELVE_DATA_API_KEY`。未設定金鑰、金鑰無效（401）或達配額上限（429）時安全略過並回報明確診斷，絕不使用非官方來源或假數字。
- **美元指數與費半來源釐清**：不再透過非官方端點抓取 ICE DXY 或 PHLX SOX；美元強弱統一以 `macro_live.py` 既有的 **FRED 官方免費 API `DTWEXBGS`（廣義美元指數 `INTL_USD_BROAD`）** 提供。
- **清除美股 13 檔 ETF 過時矛盾欄位**：清理 `backend/etf_engine.py`、`backend/us_etf_live.py` 與 `docs/data.json` 中 13 檔美股 ETF 殘留的過時 `as_of_date`（`2026-11-20`）、`bid_price`/`ask_price`/`bid_ask_spread_bps`、`primary_net_flow_value`、`return_3y_ann_pct`/`return_5y_ann_pct`/`twd_adjusted_1y_return_pct`、`weighted_roe_pct` 及過時 `missing_fields_note`（舊 11/20 費半崩跌敘述）。
- **期交所 `2026-12-31` 外資期貨未平倉本機補缺**：雲端 GitHub Actions 存取期交所 OpenAPI 偶發 403，改以本機誠實識別單次合法查詢 `openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate`（HTTP 200），補回 `2026-12-31` 外資臺股期貨未平倉淨口數 `-102,910` 口至 `docs/data.json`。
- **修復 `TW_TAIEX_INDEX` 與頂層 `dq_checks` 過時問題**：`backend/live_views.py` 與 `backend/server.py` 同步更新 `TW_TAIEX_INDEX` 的 `fetched_at`、`revision_version` 與 `macro_series.TW_TAIEX_INDEX`（不再停留在單筆 `2026-11-20`）；頂層 `dq_checks` 改由即時狀態與 `multi_agent_center.data_quality_audit` 動態產生，移除過時 `2026-11-22`／`2026-09`／`11/20` 假告警。

### 近期資料來源現況更新
- **經濟部外銷訂單（MOEA）**：目前雲端同步已正常回傳 `OK`（持續以誠實程式識別存取，若遇 403 即停不繞過）。
- **期交所 OpenAPI（TAIFEX）**：雲端 GitHub 主機偶發回傳 HTTP 403，本機環境以誠實識別查詢可正常回傳 HTTP 200。
- **美股 ETF（13 檔）**：已切換至 Twelve Data 官方 REST API，待於 GitHub Actions Secrets 設定 `TWELVE_DATA_API_KEY`（免費方案：8 次／分鐘、800 次／日）後即可每日自動更新收盤價與衍生評分。

---

## 2026-11-28

### 目標
把儀表板上「手寫、不會更新」的內容盡量換成官方即時資料；換不了的，清楚標示並說明原因。使用者不想手寫資料，要求查有沒有 API 或合法的爬取方式。

### 完成項目

| 項目 | 內容 | Commit |
|---|---|---|
| 優化第 1、2 類 | ETF 前瞻追蹤、時間軸改用真實快照、本週變化、季報、資料過期橫幅；官方總經月資料、FRED 連接器、ETF 配息與含息報酬、情境條件監控 | `f10d4ff` `3410a9e` `03207d6` `c8ac998` |
| 全球市場環境 | 第一區四張卡改成從資料讀取，每一列標資料期間與「即時／手寫」；移除手寫敘事（舊文字的景氣 41 分、美債 4.97% 已與官方不符） | `0ffb092` |
| 白話市場解讀 | 第四區四則改成規則產生：長短期結論差異、高股息配息率對含息報酬、持股重疊、債券存續期對利率的敏感度 | `197858a` |
| ETF 規模 | 上市 ETF 的規模／追蹤指數／成立日改用證交所「基金基本資料彙總表」；近 1 月規模變化與淨申購由本站逐日累積單位數歷史計算（累積滿約一個月前顯示「累積中」） | `197858a` |
| 新增自動更新的資料 | 融資餘額（證交所）、外資臺股期貨未平倉（期交所）、廣義美元指數（FRED DTWEXBGS）、外匯存款／放款與投資年增率／五大銀行購屋貸款（央行 API，項目代號取自官方代號表） | `036da0d` `53ad4cd` `3c2b3f5` `6a0b266` |

測試：全部 474 項通過；Python 3.11 相容檢查通過。每次改動都已推送 main、手動觸發同步並確認成功。

### 發現並修正的問題
- **官方逐日列殘留手寫數字**：三大法人逐日列上有手寫的融資 8,343 億（官方實際約 4,300 億）與期貨 -98,650 口。改為官方值另存 `market_stats_official`，官方列只從它同步，沒有官方值就留空。
- **期交所在雲端回傳 CSV**：同一個端點本機回 JSON、GitHub 主機回 CSV，解析器改為兩種都接受。
- **手寫數字與官方不符**：ETF 規模（0050 手寫 6,850 億，官方算 24,525 億）、00400A 成立日（手寫 2025-08-15，官方 2026-03-30）、景氣分數、美債殖利率。
- **失敗診斷**：資料來源取得失敗時，狀態欄現在會記錄 HTTP 狀態碼或回應開頭，不用再猜。

### 資料來源結論

**已接上**
- 央行統計資料庫 API：官方代號表在 `https://cpx.cbc.gov.tw/Data/ExportToAPIInfo`（PDF）。已接 EF01M01、EF07M01、BP01D01、EF03M01、EFA4M01、EH45m01。
- 證交所：`opendata/t187ap47_L`（基金基本資料）、RWD `marginTrading/MI_MARGN`（可指定日期）、除權息表。
- 期交所 OpenAPI：三大法人區分各期貨契約依日期（只有最新一天，無歷史）。
- FRED：DGS10、DFEDTARU、VIXCLS、DTWEXBGS（需要 `FRED_API_KEY`，已設定）。

**不能用或沒有來源**
- `mis.twse.com.tw`（ETF 即時淨值）：robots.txt 為 `Disallow: /`，**不使用**。我在讀到 robots.txt 之前下載過一次檔案，已刪除、內容未使用。
- 經濟部外銷訂單 CSV：本機可讀，**GitHub 主機回 403**（疑似擋海外 IP）。不偽裝瀏覽器。
- 證券劃撥存款、本國銀行存放款總餘額：央行代號表裡沒有；口徑與央行任何一張表對不上，不亂換。
- GDP：主計總處沒找到 API。
- 費城半導體指數、ICE 美元指數 DXY：沒有驗證到免費來源。
- Stooq 現在要驗證碼金鑰；Yahoo 非官方介面違反服務條款，不用。

### 目前仍是手寫（頁面皆已標示）
GDP、外銷訂單、本國銀行存放款總餘額、證券劃撥、ICE 美元指數 DXY、費半、美元兌新台幣（官方最新期之後的月份）、美國 ETF 13 檔全部欄位、台股 ETF 費用率／追蹤誤差／持股權重、上櫃 ETF（00937B、00679B）規模、八大資金池與資產配置矩陣、「生技醫療、電信、觀光餐飲與零售服務」產業的評分。摺疊存檔區（舊趨勢故事、歷史情境回顧、舊版示範回測）為歷史留存。

### 待決定事項（等使用者回覆）
1. **外銷訂單**：三選一 ── (1) 使用者電腦每月跑小腳本、把 CSV 存進專案（建議，最簡單）；(2) 在使用者電腦架 GitHub 自架 runner；(3) Cloudflare Worker 轉抓（未測，出口 IP 也可能被擋）。
2. **美國 ETF**：是否申請 Twelve Data 免費金鑰（宣稱每天 800 次、涵蓋 ETF；需向官網核對）加入 GitHub secrets。有了行情可即時算價格報酬、波動度與評分，但規模、費用率、持股、淨值與折溢價仍無來源。
3. **生技醫療等混合產業**：拆成可評分的子類，或標示「不評分」。

### 之後會自然出現的資料
- 外資期貨未平倉從今天起逐日累積。
- ETF 近 1 月規模變化與淨申購，約 12 月底起有值。
- ETF 前瞻追蹤：約 12/7 前後出現第一筆 5 日結果，滿 20 個快照日後才有統計意義。
- 季報：本季營收湊滿三個月後脫離「累積中」。

### 作業注意事項
- 對官方網站只做少量、有目標的請求，使用誠實的程式識別；被擋就停，改用 GitHub Actions 驗證，不繞過。
- Windows 下 Bash 工具會吃掉雙反斜線（`\\n` 變真換行）：含中文或跳脫字元的修補腳本一律用 Write 工具寫成檔案再執行。
- 工作流程偏好：做完並測試過 → commit、推送 main、手動觸發同步並確認成功，不需詢問。
