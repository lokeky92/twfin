"""
美股 ETF（13 檔）正式授權 API 每日行情與雙軌評分模組

合規與來源紀律：
- 採用 Twelve Data 官方 REST API（`https://api.twelvedata.com/time_series`），由環境變數 `TWELVE_DATA_API_KEY`
  以 HTTP `Authorization: apikey <key>` 標頭驗證，並使用誠實程式識別 `twfin-research-bot/1.0`。
- 不使用非官方來源或偽裝瀏覽器標頭；ICE 美元指數 (DXY) 與費城半導體指數 (SOX) 不透過非官方端點抓取，
  美元強弱由 `macro_live.py` 透過 FRED 官方免費 API（`DTWEXBGS` → `INTL_USD_BROAD`）提供。
- 若 `TWELVE_DATA_API_KEY` 未設定、配額不足或 API 回傳錯誤，絕不以假數字或過時手寫值充數，
  誠實保留空值／既有合法資料並輸出明確診斷原因（HTTP 狀態碼或未設定金鑰說明）。
- 美股股票／REITs ETF 計入 30% 美國股息預扣稅估計年拖累（僅於取得真實配息率時計算），
  美股債券與商品 ETF 屬投資組合利息或無配息，免徵 30% 預扣稅。
- 本模組獨立於台股 `etf_live.py`，且每次執行均會清理美股 ETF 過時矛盾欄位（如買賣價差、淨值、
  初級申贖、3／5 年手寫報酬與舊日期備註）。
"""
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

import etf_dividends as edv
import etf_live as el
from common import describe_error, fmt_signed as _sg, logger, now_iso, safe_float as _num
from data_health import extract_http_status, record_non_core_status

US_CORE_ETFS = ("VOO", "VTI", "VT")
SOX_METRIC_CODE = "INTL_SOX_INDEX"
DXY_METRIC_CODE = "INTL_DXY"
USD_BROAD_METRIC_CODE = "INTL_USD_BROAD"

USER_AGENT = "twfin-research-bot/1.0"
TWELVE_DATA_API_KEY_ENV = "TWELVE_DATA_API_KEY"
URL_TWELVE_DATA_TIME_SERIES = "https://api.twelvedata.com/time_series"
URL_TWELVE_DATA_DIVIDENDS = "https://api.twelvedata.com/dividends"
# Twelve Data Basic 免費方案限制每分鐘 8 次請求（每日 800 次），預設間隔 8 秒避免觸發限流
TWELVE_DATA_MIN_INTERVAL_SEC = 8.0

US_NO_SOURCE_NOTE = (
    "美股 ETF 行情需透過正式授權 API（Twelve Data，環境變數 TWELVE_DATA_API_KEY）取得每日收盤價與成交量；"
    "買賣價差、淨值與折溢價、初級市場淨申贖、3／5 年報酬、換算台幣報酬與 ROE 無免費官方即時來源而留空不補造；"
    "規模、費用率、追蹤誤差與持股權重為人工維護（非即時）。"
)

US_LABELS = dict(el.LABELS, a5="與美股核心互補性", b1="美股大盤環境", b2="相對成交熱度")


class TwelveDataAPIError(RuntimeError):
    """Twelve Data 官方 API 回傳明確錯誤（如金鑰無效、配額超限或方案限制）。"""

    def __init__(self, status_code, reason):
        self.status_code = status_code
        self.reason = reason
        super().__init__(f"API {status_code}: {reason}" if status_code else str(reason))


def _sanitize_error_text(text, api_key=None):
    cleaned = " ".join(str(text or "").split())
    if api_key:
        cleaned = cleaned.replace(api_key, "***")
    return cleaned[:160]


def parse_twelvedata_time_series(payload):
    """
    解析 Twelve Data `/time_series` 官方 JSON 回應：
    回傳依日期遞增的 bars：[(iso_date, close_usd, volume_shares, turnover_usd)]。
    若回應為錯誤物件（status == 'error' 或非 200 code），丟出 TwelveDataAPIError。
    """
    if not isinstance(payload, dict):
        return []
    status = str(payload.get("status") or "").lower()
    code = payload.get("code")
    if status == "error" or (code is not None and str(code) != "200"):
        msg = _sanitize_error_text(payload.get("message") or "unknown error")
        raise TwelveDataAPIError(code, msg)

    values = payload.get("values") or []
    if not isinstance(values, list):
        return []

    by_date = {}
    for row in values:
        if not isinstance(row, dict):
            continue
        dt = str(row.get("datetime") or "").strip()[:10]
        if len(dt) != 10 or dt[4] != "-" or dt[7] != "-":
            continue
        close = _num(row.get("close"))
        if close is None or close <= 0:
            continue
        vol = _num(row.get("volume"))
        if vol is not None and vol < 0:
            vol = None
        turnover = round(close * vol, 2) if (vol is not None and vol > 0) else None
        by_date[dt] = (dt, round(close, 4), vol, turnover)
    return [by_date[k] for k in sorted(by_date)]


def parse_twelvedata_dividends(payload):
    """
    解析 Twelve Data `/dividends` 官方 JSON 回應：
    回傳依除息日遞增的 dividends：[(ex_iso_date, cash_per_share_usd)]。
    若為方案限制或無配息資料則安全回傳空清單。
    """
    if not isinstance(payload, dict):
        return []
    if str(payload.get("status") or "").lower() == "error":
        return []
    items = payload.get("dividends") or []
    if not isinstance(items, list):
        return []
    by_date = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        dt = str(item.get("ex_date") or "").strip()[:10]
        amt = _num(item.get("amount"))
        if len(dt) != 10 or dt[4] != "-" or dt[7] != "-" or amt is None or amt <= 0:
            continue
        by_date[dt] = round(amt, 6)
    return [(k, by_date[k]) for k in sorted(by_date)]


def _http_get_json(url, api_key, timeout=20, opener=None):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Authorization": f"apikey {api_key}",
        },
    )
    if opener is not None:
        raw = opener(req, timeout)
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        return json.loads(raw)
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_twelvedata_symbol(
    symbol,
    start_date,
    end_date,
    api_key=None,
    timeout=20,
    include_dividends=False,
    opener=None,
):
    """
    透過 Twelve Data 官方 REST API 擷取單一美股 ETF 日線行情（與選用配息）。
    回傳 (bars, divs, source_name, error_reason)：
      - 成功：(bars, divs, "twelvedata", None)
      - 未設定金鑰或失敗：([], [], None, 明確診斷文字，絕不含金鑰值)
    """
    key = (api_key if api_key is not None else os.environ.get(TWELVE_DATA_API_KEY_ENV, "")).strip()
    if not key:
        return [], [], None, f"未設定 {TWELVE_DATA_API_KEY_ENV}"

    params = urllib.parse.urlencode(
        {
            "symbol": symbol,
            "interval": "1day",
            "outputsize": 500,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        }
    )
    ts_url = f"{URL_TWELVE_DATA_TIME_SERIES}?{params}"
    try:
        payload = _http_get_json(ts_url, key, timeout=timeout, opener=opener)
        bars = parse_twelvedata_time_series(payload)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body_text = exc.read().decode("utf-8", errors="replace")
            err_json = json.loads(body_text)
            if isinstance(err_json, dict) and err_json.get("message"):
                detail = f" ({_sanitize_error_text(err_json.get('message'), key)})"
        except Exception:  # noqa: BLE001
            pass
        reason = f"HTTP {exc.code}{detail}"
        logger.warning("Twelve Data %s 請求失敗：%s", symbol, reason)
        return [], [], None, reason
    except TwelveDataAPIError as exc:
        reason = _sanitize_error_text(str(exc), key)
        logger.warning("Twelve Data %s API 錯誤：%s", symbol, reason)
        return [], [], None, reason
    except (urllib.error.URLError, json.JSONDecodeError, ValueError, OSError) as exc:
        reason = _sanitize_error_text(describe_error(exc), key)
        logger.warning("Twelve Data %s 取得失敗：%s", symbol, reason)
        return [], [], None, reason

    if not bars:
        return [], [], None, "回傳空資料（無有效日線收盤價）"

    divs = []
    if include_dividends:
        div_params = urllib.parse.urlencode(
            {
                "symbol": symbol,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            }
        )
        try:
            div_payload = _http_get_json(f"{URL_TWELVE_DATA_DIVIDENDS}?{div_params}", key, timeout=timeout, opener=opener)
            divs = parse_twelvedata_dividends(div_payload)
        except Exception as exc:  # noqa: BLE001 — Basic 免費方案不含 /dividends，失敗不影響價格行情
            logger.debug("Twelve Data %s 配息端點略過：%s", symbol, type(exc).__name__)

    return bars, divs, "twelvedata", None


def us_effective_drag_pct(asset_class, ter_pct, tracking_error_pct, dividend_yield_pct):
    """
    計算美股實質年化拖累：
    - 股票與 REITs ETF：TER + 30% 股息預扣稅 + |Tracking Error|
    - 債券與商品 ETF：投資組合利息或無股息免 30% 預扣稅 → TER + |Tracking Error|
    """
    ter = float(ter_pct or 0.0)
    te = abs(float(tracking_error_pct or 0.0))
    tax_drag = 0.30 * float(dividend_yield_pct or 0.0) if asset_class in ("股票", "REITs不動產") else 0.0
    return round(ter + tax_drag + te, 3)


def _us_asset_metrics(bars):
    """沿用 el.compute_metrics 計算指標，成交值單位換算為「億美元」(turnover / 1e8)。"""
    return el.compute_metrics(bars)


def _us_facts_for(etf, m, bench, corr_core, corr_bench, beta, div_yield_pct, drag_pct):
    is_taxed = etf.get("asset_class") in ("股票", "REITs不動產")
    if is_taxed:
        tax_note = (
            f"含 30% 股息預扣稅估算總拖累 {drag_pct:.2f}%"
            if div_yield_pct is not None
            else f"暫無配息率資料，未計入股息稅前估計年拖累 {drag_pct:.2f}%"
        )
    else:
        tax_note = f"債券/商品免 30% 預扣稅，估計年拖累 {drag_pct:.2f}%"
    return {
        "a1": f"美股掛牌 {etf.get('asset_class', '')} ETF｜近 12 月現金配息率 {('%.2f%%' % div_yield_pct) if div_yield_pct is not None else 'N/A'}",
        "a2": f"最大單一持股 {_sg(etf.get('max_single'), 1, '%').lstrip('+')}、前十大 {_sg(etf.get('top10'), 1, '%').lstrip('+')}（人工維護）",
        "a3": f"近 1 年價格報酬 {_sg(m.get('ret_1y'), 1, '%')}、波動度 {_sg(m.get('vol_ann'), 1, '%').lstrip('+')}、最大回撤 {_sg(m.get('mdd'), 1, '%')}",
        "a4": f"費用率 {('%.3f%%' % etf['ter']) if etf.get('ter') is not None else 'N/A'}（{tax_note}）、20 日均成交值 {('%.2f 億美元' % m['turnover_20d_billion']) if m.get('turnover_20d_billion') else 'N/A'}",
        "a5": ("美股核心基準，不評互補性" if etf.get("code") in US_CORE_ETFS else f"與 VOO 日報酬相關係數 {('%.2f' % corr_core) if corr_core is not None else 'N/A'}"),
        "b1": f"S&P 500 (VOO) 相對 60 日均線 {_sg((bench or {}).get('vs_ma60_pct'), 1, '%')}、近 20 日波動 {_sg((bench or {}).get('vol_20d'), 1, '%').lstrip('+')}",
        "b2": f"20 日均成交值 {('%.2f 億美元' % m['turnover_20d_billion']) if m.get('turnover_20d_billion') else 'N/A'}（授權 API 日線估算）",
        "b3": f"近 1 月 {_sg(m.get('ret_1m'), 1, '%')}、近 3 月 {_sg(m.get('ret_3m'), 1, '%')}（美元價格報酬）",
        "b4": f"價格位於近 1 年區間的 {('%.0f%%' % (m['pos_1y'] * 100)) if m.get('pos_1y') is not None else 'N/A'}",
        "b5": f"波動度 {_sg(m.get('vol_ann'), 1, '%').lstrip('+')}、距 1 年高點 {_sg(m.get('dd_from_high'), 1, '%')}、Beta(VOO) {('%.2f' % beta) if beta is not None else 'N/A'}",
    }


def _us_build_texts(etf, m, bench, scores, facts, ca, cb, ta, tb):
    allk = {**scores["a"], **scores["b"]}
    real = [k for k in allk if k not in scores["missing"]]
    ranked = sorted(real, key=lambda k: allk[k], reverse=True)
    best, worst = ranked[:3], ranked[-3:][::-1]
    line = lambda ks: "；".join(f"{US_LABELS[k]} {allk[k]:.0f} 分（{facts[k]}）" for k in ks)  # noqa: E731
    advantage = f"{US_LABELS[best[0]]} {allk[best[0]]:.0f} 分：{facts[best[0]]}" if best else "資料不足，無法判斷"
    risk = f"{US_LABELS[worst[0]]} {allk[worst[0]]:.0f} 分：{facts[worst[0]]}" if worst else "資料不足，無法判斷"
    contra = []
    if abs(ta - tb) >= 15:
        contra.append(f"長期配置分數 {ta:.1f} 與短中期分數 {tb:.1f} 相差 {abs(ta - tb):.0f} 分，長短線節奏不同，應分開判讀。")
    if etf.get("is_leveraged"):
        contra.append("3 倍槓桿 ETF 每日重設曝險，震盪市將產生顯著淨值耗損，僅供極短線風控交易。")
    ma60 = m.get("ma60")
    invalid = []
    if ma60:
        invalid.append(f"收盤價跌破 60 日均線 ${ma60:.2f}（目前 ${m['last_close']:.2f}）")
    if (m.get("vol_ann") or 0) > 0:
        invalid.append(f"年化波動度由 {m['vol_ann']:.1f}% 顯著放大")
    watch = []
    if (bench or {}).get("ma60"):
        watch.append(f"S&P 500 (VOO) 是否守穩 60 日均線 ${bench['ma60']:.2f}")
    watch.append("美國 10 年期公債殖利率與聯準會利率路徑變化")
    return {
        "top_advantage": advantage,
        "top_risk": risk,
        "supporting_evidence": f"相對強項：{line(best)}。" if best else "資料不足。",
        "counter_evidence": f"相對弱項：{line(worst)}。" if worst else "資料不足。",
        "contradiction_notes": " ".join(contra) if contra else "目前長短線訊號未見重大矛盾。",
        "invalidation_conditions": "；".join(invalid) + "。",
        "next_watch_indicator": "；".join(watch) + "。",
    }


def clean_stale_us_etf_fields(conn):
    """
    清理 13 檔美股 ETF 殘留的過時矛盾欄位：
    - 移除無官方來源的買賣價差 (bid_price/ask_price/bid_ask_spread_bps)、淨值折溢價、
      初級申贖淨額、3／5 年手寫報酬、換算台幣報酬與 ROE，一律留空 (NULL)。
    - 將過時的 missing_fields_note（如 11/20 費半重挫、無缺失等）統一更新為誠實揭露說明。
    - 將 etf_master.as_of_date 對齊至各美股 ETF 最新的 etf_daily_metrics.trade_date。
    """
    cur = conn.cursor()
    us_codes = [r[0] for r in cur.execute("SELECT etf_code FROM etf_master WHERE listing_market = 'US' ORDER BY etf_code")]
    cleaned = 0
    for code in us_codes:
        cur.execute(
            """DELETE FROM etf_daily_metrics WHERE etf_code = ?
               AND rowid NOT IN (SELECT MAX(rowid) FROM etf_daily_metrics WHERE etf_code = ?)""",
            (code, code),
        )
        cur.execute(
            """UPDATE etf_daily_metrics SET
                   nav_price = NULL,
                   premium_discount_pct = NULL,
                   bid_price = NULL,
                   ask_price = NULL,
                   bid_ask_spread_bps = NULL,
                   primary_net_flow_value = NULL,
                   return_3y_ann_pct = NULL,
                   return_5y_ann_pct = NULL,
                   twd_adjusted_1y_return_pct = NULL,
                   weighted_roe_pct = NULL,
                   missing_fields_note = ?
               WHERE etf_code = ?""",
            (US_NO_SOURCE_NOTE, code),
        )
        row = cur.execute("SELECT trade_date FROM etf_daily_metrics WHERE etf_code = ? LIMIT 1", (code,)).fetchone()
        if row and row["trade_date"]:
            cur.execute("UPDATE etf_master SET as_of_date = ? WHERE etf_code = ?", (row["trade_date"], code))
        cleaned += 1
    try:
        from macro_live import archive_retired_market_macros
        archive_retired_market_macros(conn)
    except Exception:  # noqa: BLE001
        pass
    return cleaned


def _normalize_fetch_result(res):
    if not isinstance(res, tuple):
        return [], [], None, "fetcher 回傳格式無效"
    if len(res) == 4:
        return res
    if len(res) == 3:
        bars, divs, src = res
        return bars, divs, src, (None if bars else "無回傳資料")
    return [], [], None, "fetcher 回傳格式無效"


def apply_live_us_etf(
    conn=None,
    today=None,
    fetch_enabled=True,
    fetcher=None,
    api_key=None,
    min_interval_sec=None,
):
    """
    透過正式授權 API（Twelve Data）補抓美股 13 檔 ETF 日線行情並更新指標與雙軌評分。
    - 每次執行一律清理美股 ETF 過時矛盾欄位。
    - 若未設定 TWELVE_DATA_API_KEY（且未傳入測試用 fetcher），安全略過網路請求並回傳明確診斷；
      若資料庫中亦無既有美股歷史行情，回傳 {"applied": False, "reason": ...}，絕不寫入假數字。
    """
    from db import get_connection

    today = today or date.today()
    start_date = today - timedelta(days=540)
    ym = f"{today.year}{today.month:02d}"
    own = conn is None
    conn = conn or get_connection()
    key = (api_key if api_key is not None else os.environ.get(TWELVE_DATA_API_KEY_ENV, "")).strip()
    interval = (
        float(min_interval_sec)
        if min_interval_sec is not None
        else (0.0 if fetcher is not None else TWELVE_DATA_MIN_INTERVAL_SEC)
    )

    try:
        cur = conn.cursor()
        us_codes = [r[0] for r in cur.execute("SELECT etf_code FROM etf_master WHERE listing_market = 'US' ORDER BY etf_code")]
        if not us_codes:
            return {"applied": False, "reason": "無美股 ETF 主檔", "etfs": 0, "status": {}, "errors": {}}

        clean_stale_us_etf_fields(conn)
        conn.commit()

        fetched_count = 0
        fetch_failures = 0
        skipped_cached = 0
        latest_fetched_date = None
        status = {}
        errors = {}
        health_record = None

        if fetch_enabled:
            if fetcher is None and not key:
                msg = f"略過：未設定 {TWELVE_DATA_API_KEY_ENV}（美股 ETF 正式授權 API 金鑰未設定，不使用非官方來源）"
                logger.warning(msg)
                status["TWELVE_DATA"] = msg
                health_record = ("SKIPPED", None, 0, None, f"未設定 {TWELVE_DATA_API_KEY_ENV}（合規略過，美股 13 檔 ETF 暫無法更新）", False)
            else:
                today_str = today.isoformat()
                done = {
                    (r["etf_code"], r["ym"]): r["fetched_at"]
                    for r in cur.execute("SELECT etf_code, ym, fetched_at FROM etf_history_fetch")
                }
                us_div_rows = 0
                requested_any = False
                for code in us_codes:
                    last_at = done.get((code, ym))
                    if last_at and str(last_at)[:10] >= today_str:
                        skipped_cached += 1
                        continue
                    if requested_any and interval > 0:
                        time.sleep(interval)
                    requested_any = True
                    try:
                        if fetcher is not None:
                            raw_res = fetcher(code, start_date, today)
                        else:
                            raw_res = fetch_twelvedata_symbol(code, start_date, today, api_key=key)
                        bars, divs, _src, err = _normalize_fetch_result(raw_res)
                    except Exception as exc:  # noqa: BLE001
                        bars, divs, err = [], [], _sanitize_error_text(describe_error(exc), key)

                    if err or not bars:
                        fetch_failures += 1
                        diag = err or "回傳空資料"
                        errors[code] = diag
                        logger.warning("美股 ETF %s 擷取失敗：%s", code, diag)
                        # 金鑰無效 (401) 或達配額上限 (429) 時立即停止本輪請求，避免浪費額度或觸發封鎖
                        if any(tok in diag for tok in ("HTTP 401", "API 401", "HTTP 429", "API 429")):
                            status["TWELVE_DATA"] = f"中止：{diag}"
                            break
                        continue

                    now = now_iso()
                    cur.executemany(
                        "INSERT OR REPLACE INTO etf_price_history VALUES (?,?,?,?,?,?)",
                        [(code, d, c, v, t, "US") for d, c, v, t in bars],
                    )
                    if divs:
                        cur.executemany(
                            "INSERT OR REPLACE INTO etf_dividends VALUES (?,?,?,?,?)",
                            [(code, ex_dt, amt, "US", now) for ex_dt, amt in divs],
                        )
                        us_div_rows += len(divs)
                    cur.execute("INSERT OR REPLACE INTO etf_history_fetch VALUES (?,?,?,?,?)", (code, ym, "US", now, len(bars)))
                    conn.commit()
                    fetched_count += 1
                    bar_last = bars[-1][0]
                    if bar_last and (latest_fetched_date is None or bar_last > latest_fetched_date):
                        latest_fetched_date = bar_last

                first_err = next(iter(errors.values()), None)
                first_http = extract_http_status(first_err) if first_err else None
                if "TWELVE_DATA" not in status:
                    if fetch_failures and not fetched_count:
                        status["TWELVE_DATA"] = f"失敗：{first_err or '未知錯誤'}"
                    elif fetch_failures:
                        status["TWELVE_DATA"] = f"部分成功（成功 {fetched_count} / 失敗 {fetch_failures}）"
                    else:
                        status["TWELVE_DATA"] = "OK"

                if fetch_failures and not fetched_count:
                    health_record = ("ERROR", latest_fetched_date, 0, first_http, f"Twelve Data 擷取失敗：{first_err or '未知錯誤'}，保留既有資料", False)
                elif fetch_failures:
                    health_record = ("WARNING", latest_fetched_date, fetched_count, first_http, f"Twelve Data 部分成功（成功 {fetched_count} / 失敗 {fetch_failures}，首筆：{first_err}）", False)
                elif fetched_count > 0:
                    health_record = ("OK", latest_fetched_date, fetched_count, 200, f"Twelve Data 美股 {fetched_count}/{len(us_codes)} 檔同步完成（最新日 {latest_fetched_date or 'N/A'}）", False)
                else:
                    health_record = ("SKIPPED", latest_fetched_date, skipped_cached, None, f"今日已完成美股 {skipped_cached}/{len(us_codes)} 檔同步（略過重複請求）", True)

                if us_div_rows:
                    cur.execute(
                        "INSERT OR REPLACE INTO etf_dividend_fetch VALUES (?,?,?,?,?)",
                        ("US", start_date.isoformat(), today_str, now_iso(), us_div_rows),
                    )
                    conn.commit()
        else:
            status["TWELVE_DATA"] = "略過：fetch_enabled=False"
            health_record = ("SKIPPED", None, 0, None, "fetch_enabled=False（略過 Twelve Data 連線）", False)

        series = {c: el._series(cur, c) for c in us_codes}
        series = {c: s for c, s in series.items() if s}
        latest_series_date = max((s[-1][0] for s in series.values() if s), default=None)
        if health_record is not None:
            h_outcome, h_date, h_cnt, h_http, h_msg, h_cskip = health_record
            record_non_core_status(
                conn,
                "us_etf_twelvedata",
                h_outcome,
                data_date=h_date or latest_series_date,
                record_count=h_cnt or len(series),
                http_status=h_http,
                message=h_msg,
                now_str=now_iso(),
                compliant_skip=h_cskip,
            )
            conn.commit()
        if not series:
            conn.commit()
            reason = status.get("TWELVE_DATA") or "無美股 ETF 歷史行情"
            return {
                "applied": False,
                "reason": reason,
                "etfs": 0,
                "fetched": fetched_count,
                "fetch_failures": fetch_failures,
                "status": status,
                "errors": errors,
            }

        voo_raw = series.get("VOO") or []
        voo_series = [(d, c) for d, c, _v, _t in el.continuous_segment(voo_raw)[0]]
        if voo_series:
            voo_m = _us_asset_metrics(voo_raw)
            v_rets = el._returns([c for _d, c in voo_series[-21:]])
            voo_m["vol_20d"] = round(el.statistics.pstdev(v_rets) * el.math.sqrt(el.TRADING_DAYS) * 100, 2) if len(v_rets) >= 15 else None
        else:
            voo_m = None

        divs_all, _ = edv.load(conn)
        now = now_iso()
        updated = 0
        for code, s in series.items():
            mst = cur.execute("SELECT * FROM etf_master WHERE etf_code = ?", (code,)).fetchone()
            dm = cur.execute("SELECT * FROM etf_daily_metrics WHERE etf_code = ?", (code,)).fetchone()
            al = cur.execute("SELECT * FROM etf_allocation_summary WHERE etf_code = ?", (code,)).fetchone()
            if not mst:
                continue
            m = _us_asset_metrics(s)
            clean_s = el.continuous_segment(s)[0]
            asset = [(d, c) for d, c, _v, _t in clean_s]
            beta, corr_voo = el.beta_corr(asset, voo_series) if voo_series else (None, None)

            has_divs = bool(divs_all.get(code))
            dv = edv.dividend_metrics(clean_s, divs_all.get(code, []), m["last_close"], has_divs)
            div_yield = dv.get("dividend_yield_pct") if has_divs else None
            ret_1y_total = dv.get("ret_1y_total") if has_divs else None
            drag_pct = us_effective_drag_pct(mst["asset_class"], mst["total_expense_ratio_pct"], mst["tracking_error_pct"], div_yield)

            etf = {
                "code": code,
                "asset_class": mst["asset_class"],
                "equity": mst["asset_class"] == "股票",
                "is_leveraged": bool(mst["is_leveraged_or_inverse"]),
                "ter": drag_pct,
                "raw_ter": mst["total_expense_ratio_pct"],
                "tracking_error": mst["tracking_error_pct"],
                "spread_bps": None,
                "weighted_pe": dm["weighted_pe"] if dm else None,
                "weighted_yoy": dm["weighted_rev_yoy_pct"] if dm else None,
                "top10": al["top10_concentration_pct"] if al else None,
                "max_single": al["max_single_weight_pct"] if al else None,
                "insti_ratio_pct": None,
            }
            sc = el.score_model(etf, m, voo_m, corr_voo if code not in US_CORE_ETFS else None)
            ta, tb = el.totals(sc)
            ca, cb = el.conclusion_a(ta, etf, sc["missing"]), el.conclusion_b(tb, etf, sc["missing"])
            facts = _us_facts_for(etf, m, voo_m, corr_voo, corr_voo, beta, div_yield, drag_pct)
            tx = _us_build_texts(etf, m, voo_m, sc, facts, ca, cb, ta, tb)
            missing_pct = round(len(sc["missing"]) / 10 * 100, 1)

            full = dict(
                m,
                **dv,
                market="US",
                effective_drag_pct=drag_pct,
                beta=beta,
                corr_voo=corr_voo,
                facts=facts,
                missing=sc["missing"],
            )
            cur.execute("INSERT OR REPLACE INTO etf_live_metrics VALUES (?,?,?)", (code, m["last_date"], json.dumps(full, ensure_ascii=False)))
            cur.execute(
                """DELETE FROM etf_daily_metrics WHERE etf_code = ?
                   AND rowid NOT IN (SELECT MAX(rowid) FROM etf_daily_metrics WHERE etf_code = ?)""",
                (code, code),
            )
            cur.execute(
                """UPDATE etf_daily_metrics SET
                       trade_date = ?, close_price = ?, change_pct = ?, volume_shares = ?, turnover_value = ?,
                       nav_price = NULL, premium_discount_pct = NULL,
                       bid_price = NULL, ask_price = NULL, bid_ask_spread_bps = NULL,
                       primary_net_flow_value = NULL,
                       dividend_yield_pct = ?,
                       return_1y_total_pct = ?,
                       return_3y_ann_pct = NULL, return_5y_ann_pct = NULL, twd_adjusted_1y_return_pct = NULL,
                       return_price_only_1y_pct = ?, annualized_volatility_pct = ?, max_drawdown_pct = ?,
                       beta_vs_market = ?, corr_us_stock = ?, weighted_roe_pct = NULL,
                       missing_fields_note = ?, metrics_source = 'live'
                   WHERE etf_code = ?""",
                (
                    m["last_date"],
                    m["last_close"],
                    m["change_pct"],
                    m["volume_shares"],
                    m["turnover_twd"],
                    div_yield,
                    ret_1y_total,
                    m.get("ret_1y"),
                    m.get("vol_ann"),
                    m.get("mdd"),
                    beta,
                    corr_voo,
                    US_NO_SOURCE_NOTE,
                    code,
                ),
            )
            cur.execute("UPDATE etf_master SET as_of_date = ? WHERE etf_code = ?", (m["last_date"], code))
            prev_type = cur.execute("SELECT eval_methodology_type FROM etf_dual_scores WHERE etf_code = ?", (code,)).fetchone()
            cur.execute(
                """INSERT OR REPLACE INTO etf_dual_scores
                   (etf_code, as_of_date, model_version, eval_methodology_type,
                    score_a_underlying_quality, score_a_diversification_role, score_a_long_valuation_rr, score_a_cost_liquidity_track,
                    score_a_complementarity, total_score_a_long_term, conclusion_a_long_term,
                    score_b_macro_environment, score_b_flow_and_breadth, score_b_trend_and_momentum, score_b_valuation_and_pos,
                    score_b_vol_event_downside, total_score_b_short_mid, conclusion_b_short_mid,
                    divergence_tag, top_advantage, top_risk, supporting_evidence, counter_evidence, contradiction_notes,
                    invalidation_conditions, next_watch_indicator, credibility_grade, missing_data_pct, score_source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'live')""",
                (
                    code,
                    m["last_date"],
                    "ETF_US_LIVE_v1",
                    prev_type["eval_methodology_type"] if prev_type else mst["sub_category"],
                    sc["a"]["a1"],
                    sc["a"]["a2"],
                    sc["a"]["a3"],
                    sc["a"]["a4"],
                    sc["a"]["a5"],
                    ta,
                    ca,
                    sc["b"]["b1"],
                    sc["b"]["b2"],
                    sc["b"]["b3"],
                    sc["b"]["b4"],
                    sc["b"]["b5"],
                    tb,
                    cb,
                    el.divergence_tag(etf, ca, cb, ta, tb),
                    tx["top_advantage"],
                    tx["top_risk"],
                    tx["supporting_evidence"],
                    tx["counter_evidence"],
                    tx["contradiction_notes"],
                    tx["invalidation_conditions"],
                    tx["next_watch_indicator"],
                    el.credibility(m, sc["missing"]),
                    missing_pct,
                ),
            )
            cur.execute(
                """INSERT OR REPLACE INTO etf_score_history
                   (etf_code, snapshot_date, score_a, score_b, conclusion_a, conclusion_b, is_leveraged, missing_count, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (code, m["last_date"], ta, tb, ca, cb, 1 if etf["is_leveraged"] else 0, len(sc["missing"]), now),
            )
            updated += 1

        conn.commit()
        return {
            "applied": True,
            "etfs": updated,
            "fetched": fetched_count,
            "fetch_failures": fetch_failures,
            "status": status,
            "errors": errors,
        }
    finally:
        if own:
            conn.close()


def _latest_macro_map(cur, codes):
    out = {}
    for code in codes:
        row = cur.execute(
            """SELECT metric_code, period_covered, cleaned_value, mom_pct, yoy_pct, revision_version
               FROM macro_observations WHERE metric_code = ?
               ORDER BY period_covered DESC, CASE WHEN revision_version LIKE 'live%' THEN 0 ELSE 1 END LIMIT 1""",
            (code,),
        ).fetchone()
        if row:
            out[code] = dict(row)
    return out


def _fmt_etf_list(items, fn):
    return "、".join(f"{r['code']} {r['name']}（{fn(r)}）" for r in items) or "無"


def _upsert_etf_report(cur, rep):
    cur.execute(
        """INSERT OR REPLACE INTO etf_research_reports
           (etf_report_id, report_type, report_title, as_of_date, q1_what_happened, q2_supporting_data, q3_affected_etfs,
            q4_positive_impacts, q5_negative_impacts, q6_next_watch, q7_invalidation, primary_sources, version_tag, text_source)
           VALUES (:etf_report_id, :report_type, :report_title, :as_of_date, :q1_what_happened, :q2_supporting_data, :q3_affected_etfs,
                   :q4_positive_impacts, :q5_negative_impacts, :q6_next_watch, :q7_invalidation, :primary_sources, :version_tag, 'live')""",
        rep,
    )
    cur.execute(
        """DELETE FROM etf_research_reports
           WHERE text_source = 'live' AND report_type = ? AND etf_report_id NOT IN
             (SELECT etf_report_id FROM etf_research_reports WHERE text_source = 'live' AND report_type = ?
              ORDER BY etf_report_id DESC LIMIT ?)""",
        (rep["report_type"], rep["report_type"], el.KEEP_REPORTS),
    )


def apply_live_etf_reports(conn=None):
    """
    以資料庫中所有 score_source='live' 的台美股 ETF 即時行情與總經快照，
    自動產生並寫入每週報告、每月報告與重大事件報告（取代舊手寫範本）。
    """
    from db import get_connection

    own = conn is None
    conn = conn or get_connection()
    try:
        cur = conn.cursor()
        rows = []
        raw_rows = cur.execute(
            """SELECT m.etf_code, m.etf_name, m.listing_market, m.asset_class, m.is_leveraged_or_inverse,
                      d.trade_date, d.close_price, d.change_pct, d.dividend_yield_pct, d.return_1y_total_pct,
                      s.total_score_a_long_term, s.total_score_b_short_mid
               FROM etf_master m
               JOIN etf_daily_metrics d ON m.etf_code = d.etf_code
               JOIN etf_dual_scores s ON m.etf_code = s.etf_code
               WHERE s.score_source = 'live'"""
        ).fetchall()
        for r in raw_rows:
            code = r["etf_code"]
            hist = [
                h["close_price"]
                for h in cur.execute(
                    "SELECT close_price FROM etf_price_history WHERE etf_code = ? ORDER BY trade_date",
                    (code,),
                )
                if h["close_price"] and float(h["close_price"]) > 0
            ]
            ret_5d = round((hist[-1] / hist[-6] - 1.0) * 100.0, 2) if len(hist) >= 6 else None
            ret_20d = round((hist[-1] / hist[-21] - 1.0) * 100.0, 2) if len(hist) >= 21 else None
            rows.append({
                "code": code,
                "name": r["etf_name"],
                "market": r["listing_market"],
                "asset_class": r["asset_class"] or "",
                "leveraged": bool(r["is_leveraged_or_inverse"]),
                "trade_date": str(r["trade_date"] or "")[:10],
                "close": _num(r["close_price"]),
                "chg": _num(r["change_pct"]),
                "yield_pct": _num(r["dividend_yield_pct"]),
                "ret_5d": ret_5d,
                "ret_20d": ret_20d,
                "ta": _num(r["total_score_a_long_term"]),
                "tb": _num(r["total_score_b_short_mid"]),
            })
        if not rows:
            return {"applied": False, "reports": []}

        dates = [r["trade_date"] for r in rows if len(r["trade_date"]) == 10]
        if not dates:
            return {"applied": False, "reports": []}
        latest_date = max(dates)
        dt_obj = date.fromisoformat(latest_date)
        iso_year, iso_week, _ = dt_obj.isocalendar()
        week_tag = f"{iso_year}W{iso_week:02d}"
        month_tag = f"{dt_obj.year}{dt_obj.month:02d}"

        macros = _latest_macro_map(
            cur,
            ("TW_TAIEX_INDEX", USD_BROAD_METRIC_CODE, "US_10Y_YIELD"),
        )
        taiex_v = _num((macros.get("TW_TAIEX_INDEX") or {}).get("cleaned_value"))
        usd_broad_v = _num((macros.get(USD_BROAD_METRIC_CODE) or {}).get("cleaned_value"))
        us10y_v = _num((macros.get("US_10Y_YIELD") or {}).get("cleaned_value"))
        macro_parts = []
        if taiex_v is not None:
            macro_parts.append(f"加權指數 {taiex_v:,.2f}")
        if usd_broad_v is not None:
            macro_parts.append(f"廣義美元指數(FRED) {usd_broad_v:.2f}")
        if us10y_v is not None:
            macro_parts.append(f"美債10Y {us10y_v:.2f}%")
        macro_line = "｜".join(macro_parts) if macro_parts else "總經指標持續同步中"

        tw_rows = [r for r in rows if r["market"] == "TW"]
        us_rows = [r for r in rows if r["market"] == "US"]
        core_rows = [r for r in rows if not r["leveraged"]]
        src_note = (
            "TWSE/TPEx 官方 OpenAPI、FRED 官方總經 API（含廣義美元指數 DTWEXBGS）"
            "與 Twelve Data 正式授權 API（有設定金鑰時）；本報告由機械式規則自動產生"
        )

        fmt_ta = lambda r: f"{r['ta']:.1f} 分"  # noqa: E731
        fmt_tb = lambda r: f"{r['tb']:.1f} 分"  # noqa: E731
        fmt_yd = lambda r: f"{r['yield_pct']:.2f}%"  # noqa: E731
        fmt_ev = lambda r: (f"{_sg(r['chg'], 2, '%')}／模型B {r['tb']:.1f}" if r["tb"] is not None else _sg(r["chg"], 2, "%"))  # noqa: E731

        # 1. 每週報告 (5 個交易日報酬 + 雙軌評分領先)
        r5 = [r for r in rows if r["ret_5d"] is not None]
        w_gain = sorted(r5, key=lambda r: -r["ret_5d"])[:3]
        w_loss = sorted(r5, key=lambda r: r["ret_5d"])[:3]
        b_top = sorted((r for r in core_rows if r["tb"] is not None), key=lambda r: -r["tb"])[:3]
        a_top = sorted((r for r in core_rows if r["ta"] is not None), key=lambda r: -r["ta"])[:3]
        weekly_rep = {
            "etf_report_id": f"ETF_RPT_LIVE_WEEKLY_{week_tag}",
            "report_type": "每週報告",
            "report_title": f"【台美 ETF 即時週報】{iso_year}-W{iso_week:02d}（截至 {latest_date}）",
            "as_of_date": f"{latest_date}（涵蓋台股 {len(tw_rows)} 檔＋美股 {len(us_rows)} 檔即時行情）",
            "q1_what_happened": f"近 5 個交易日共追蹤 {len(rows)} 檔台美 ETF。強勢領漲：{_fmt_etf_list(w_gain, lambda r: _sg(r['ret_5d'], 2, '%'))}；弱勢修正：{_fmt_etf_list(w_loss, lambda r: _sg(r['ret_5d'], 2, '%'))}。",
            "q2_supporting_data": f"同期市場環境：{macro_line}。",
            "q3_affected_etfs": f"長天期模型 A 評分領先（不含槓桿）：{_fmt_etf_list(a_top, fmt_ta)}。",
            "q4_positive_impacts": f"短中期模型 B 環境分數最高：{_fmt_etf_list(b_top, fmt_tb)}。",
            "q5_negative_impacts": "若美債 10Y 殖利率維持高檔或美元走強，高波動科技型與槓桿型 ETF 需留意回撤耗損風險。",
            "q6_next_watch": "1. 觀察美債 10Y 與 FRED 廣義美元指數是否轉弱以減輕成長股估值壓力；2. 追蹤台美核心市值型 ETF 趨勢同步性。",
            "q7_invalidation": "若台美核心 ETF 跌破中期均線且模型 B 分數全面轉弱，應回歸長天期分批與防禦配置紀律。",
            "primary_sources": src_note,
            "version_tag": f"live-ETF-W-{week_tag}",
        }

        # 2. 每月報告 (20 個交易日報酬 + 資產類別比較 + 殖利率)
        r20 = [r for r in rows if r["ret_20d"] is not None]
        m_gain = sorted(r20, key=lambda r: -r["ret_20d"])[:3]
        m_loss = sorted(r20, key=lambda r: r["ret_20d"])[:3]
        y_top = sorted((r for r in core_rows if r["yield_pct"] is not None and r["yield_pct"] > 0), key=lambda r: -r["yield_pct"])[:3]
        cls_perf = {}
        for r in r20:
            cls = r["asset_class"] or "其他"
            cls_perf.setdefault(cls, []).append(r["ret_20d"])
        cls_summary = "、".join(f"{k} 平均 {_sg(sum(v)/len(v), 2, '%')}（{len(v)} 檔）" for k, v in sorted(cls_perf.items(), key=lambda kv: -(sum(kv[1])/len(kv[1])))) or "資料累積中"
        monthly_rep = {
            "etf_report_id": f"ETF_RPT_LIVE_MONTHLY_{month_tag}",
            "report_type": "每月報告",
            "report_title": f"【台美 ETF 即時月報】{dt_obj.year}年{dt_obj.month:02d}月（截至 {latest_date}）",
            "as_of_date": f"{latest_date}（涵蓋台股 {len(tw_rows)} 檔＋美股 {len(us_rows)} 檔即時行情）",
            "q1_what_happened": f"近 20 個交易日各資產類別表現：{cls_summary}。強勢標的：{_fmt_etf_list(m_gain, lambda r: _sg(r['ret_20d'], 2, '%'))}；相對落後：{_fmt_etf_list(m_loss, lambda r: _sg(r['ret_20d'], 2, '%'))}。",
            "q2_supporting_data": f"本月宏觀基準：{macro_line}。現金配息率最高（不含槓桿）：{_fmt_etf_list(y_top, fmt_yd)}。",
            "q3_affected_etfs": f"長天期配置核心（模型 A 最高）：{_fmt_etf_list(a_top, fmt_ta)}。",
            "q4_positive_impacts": "股票與債券具互補效果，配息現金流搭配核心市值型 ETF 可降低單一風格波動風險。",
            "q5_negative_impacts": "美股股票／REITs ETF 若有配息率已計入 30% 股息預扣稅年拖累，高殖利率標的仍須防範「賺配息、賠價差」。",
            "q6_next_watch": "1. 追蹤下月台股除權息與配息率變化；2. 檢視美債殖利率與總經循環對股債相關係數的影響。",
            "q7_invalidation": "若股債出現同步急跌且美元大幅走強，代表流動性緊縮情境升溫，需提高現金防禦比重。",
            "primary_sources": src_note,
            "version_tag": f"live-ETF-M-{month_tag}",
        }

        # 3. 重大事件報告 (單日異動 >= 2.0% 或總經劇烈波動偵測)
        big_moves = sorted((r for r in rows if r["chg"] is not None and abs(r["chg"]) >= 2.0), key=lambda r: -abs(r["chg"]))
        if big_moves:
            ev_q1 = f"{latest_date} 偵測到 {len(big_moves)} 檔台美 ETF 單日漲跌幅達 2% 以上：{_fmt_etf_list(big_moves[:6], lambda r: _sg(r['chg'], 2, '%'))}。"
            ev_title = f"【ETF 異動事件報告】{latest_date}（{len(big_moves)} 檔單日波動≥2%）"
            ev_q3 = f"主要受影響標的：{_fmt_etf_list(big_moves[:6], fmt_ev)}。"
        else:
            ev_q1 = f"{latest_date} 台美 {len(rows)} 檔追蹤 ETF 均無單日漲跌幅達 2% 以上之極端波動，盤面呈現常態輪動。"
            ev_title = f"【ETF 市場動態掃描】{latest_date}（無≥2%極端波動）"
            ev_q3 = f"目前短中期分數領先標的：{_fmt_etf_list(b_top, fmt_tb)}。"
        event_rep = {
            "etf_report_id": f"ETF_RPT_LIVE_EVENT_{latest_date.replace('-', '')}",
            "report_type": "重大事件報告",
            "report_title": ev_title,
            "as_of_date": f"{latest_date}（自動異動監控，門檻：單日 |漲跌幅| ≥ 2.0%）",
            "q1_what_happened": ev_q1,
            "q2_supporting_data": f"事件當日總經快照：{macro_line}。",
            "q3_affected_etfs": ev_q3,
            "q4_positive_impacts": "單日急跌但基本面與長期評分（模型 A）未變之核心寬基 ETF，提供長天期分批檢視時點。",
            "q5_negative_impacts": "槓桿型 ETF 在高波動日易出現明顯追蹤偏離與每日重設損耗，不宜作為長天期核心持有部位。",
            "q6_next_watch": "觀察隔日美債 10Y 殖利率、廣義美元指數及外資期現貨籌碼是否延續同方向變動。",
            "q7_invalidation": "若波動迅速收斂且核心指數重返短期均線之上，該單日事件視為常態技術性換手。",
            "primary_sources": src_note,
            "version_tag": f"live-ETF-E-{latest_date.replace('-', '')}",
        }

        cur.execute("DELETE FROM etf_research_reports WHERE report_type IN ('每週報告', '每月報告', '重大事件報告') AND text_source = 'seed'")
        created_ids = []
        for rep in (weekly_rep, monthly_rep, event_rep):
            _upsert_etf_report(cur, rep)
            created_ids.append(rep["etf_report_id"])

        if us_rows:
            cur.execute(
                """UPDATE etf_research_reports
                   SET as_of_date = REPLACE(as_of_date, '美股 ETF 無官方來源，不在本報告', ?)
                   WHERE report_type = '每日報告' AND text_source = 'live'""",
                (f"美股 {len(us_rows)} 檔已於週／月／事件報告同步即時評分",),
            )
        conn.commit()
        return {"applied": True, "reports": created_ids, "tw_count": len(tw_rows), "us_count": len(us_rows)}
    finally:
        if own:
            conn.close()
