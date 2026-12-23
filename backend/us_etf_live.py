"""
美股 ETF（13 檔）與費城半導體指數（PHLX SOX）免金鑰每日即時行情模組

來源（雙重免費公開來源 + 斷線保護）：
1. Yahoo Finance v8 Chart JSON（免金鑰）：提供近 2 年逐日收盤價、成交量與股息除息紀錄 (events=div)
2. Stooq 每日歷史 CSV（免金鑰）：作為 Yahoo 限流或異常時的自動備援來源

紀律與防呆：
- 若某標的兩邊都抓不到資料（或離線），僅記錄 warning 並保留既有資料庫／種子資料，絕不中止主排程。
- 美股股票／REITs ETF 計入 30% 美國股息預扣稅估計年拖累，美股債券 ETF 屬投資組合利息免徵 30% 預扣稅。
- 本模組完全獨立於台股 `etf_live.py`，且只有在 `etf_price_history` 確實存在美股 ETF 歷史列時才重算美股雙軌評分。
"""
import csv
import io
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

import etf_dividends as edv
import etf_live as el
from common import fmt_signed as _sg, logger, now_iso, safe_float as _num

US_CORE_ETFS = ("VOO", "VTI", "VT")
SOX_METRIC_CODE = "INTL_SOX_INDEX"
SOX_INDEX_NAME = "PHLX_SOX"
SOX_YAHOO_SYMBOL = "%5ESOX"
SOX_STOOQ_SYMBOL = "^sox"
DXY_METRIC_CODE = "INTL_DXY"
DXY_INDEX_NAME = "ICE 美元指數 (DXY)"
DXY_YAHOO_SYMBOL = "DX-Y.NYB"
DXY_STOOQ_SYMBOL = "dx.f"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

URL_YAHOO_CHART_1 = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=2y&interval=1d&events=div"
URL_YAHOO_CHART_2 = "https://query2.finance.yahoo.com/v8/finance/chart/{sym}?range=2y&interval=1d&events=div"
URL_STOOQ_CSV = "https://stooq.com/q/d/l/?s={sym}&d1={d1}&d2={d2}&i=d"

US_LABELS = dict(el.LABELS, a5="與美股核心互補性", b1="美股大盤環境", b2="相對成交熱度")


def parse_yahoo_chart_json(payload):
    """
    解析 Yahoo Finance v8 chart JSON：
    回傳 (bars, dividends)：
      - bars: [(iso_date, close_usd, volume_shares, turnover_usd)] 依日期遞增
      - dividends: [(ex_iso_date, cash_per_share_usd)] 依日期遞增
    """
    if not isinstance(payload, dict):
        return [], []
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        return [], []
    res = results[0] or {}
    timestamps = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    by_date = {}
    for i, ts in enumerate(timestamps):
        if ts is None or i >= len(closes):
            continue
        close = _num(closes[i])
        if close is None or close <= 0:
            continue
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()
        vol = _num(vols[i]) if i < len(vols) else None
        if vol is not None and vol < 0:
            vol = None
        turnover = round(close * vol, 2) if (vol is not None and vol > 0) else None
        by_date[dt] = (dt, round(close, 4), vol, turnover)

    divs_raw = ((res.get("events") or {}).get("dividends") or {})
    div_by_date = {}
    if isinstance(divs_raw, dict):
        for item in divs_raw.values():
            if not isinstance(item, dict):
                continue
            ts = item.get("date")
            amt = _num(item.get("amount"))
            if ts is None or amt is None or amt <= 0:
                continue
            dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()
            div_by_date[dt] = round(amt, 6)

    bars = [by_date[k] for k in sorted(by_date)]
    divs = [(k, div_by_date[k]) for k in sorted(div_by_date)]
    return bars, divs


def parse_stooq_csv(csv_text):
    """解析 Stooq 每日行情 CSV -> [(iso_date, close, volume, turnover_usd)]。"""
    text = str(csv_text or "").strip()
    if not text or "Exceeded" in text or "No data" in text:
        return []
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "Date" not in reader.fieldnames or "Close" not in reader.fieldnames:
        return []
    by_date = {}
    for row in reader:
        dt = str(row.get("Date") or "").strip()[:10]
        if len(dt) != 10 or dt[4] != "-" or dt[7] != "-":
            continue
        close = _num(row.get("Close"))
        if close is None or close <= 0:
            continue
        vol = _num(row.get("Volume"))
        if vol is not None and vol < 0:
            vol = None
        turnover = round(close * vol, 2) if (vol is not None and vol > 0) else None
        by_date[dt] = (dt, round(close, 4), vol, turnover)
    return [by_date[k] for k in sorted(by_date)]


def _http_get_text(url, timeout=15):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/csv, */*",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_us_symbol(yahoo_sym, stooq_sym, start_date, end_date, timeout=15):
    """先試 Yahoo v8 Chart (含配息)；若失敗或筆數不足則自動改抓 Stooq CSV。"""
    for tmpl in (URL_YAHOO_CHART_1, URL_YAHOO_CHART_2):
        try:
            raw = _http_get_text(tmpl.format(sym=yahoo_sym), timeout=timeout)
            bars, divs = parse_yahoo_chart_json(json.loads(raw))
            if len(bars) >= 5:
                return bars, divs, "yahoo"
        except (urllib.error.URLError, json.JSONDecodeError, ValueError, OSError) as exc:
            logger.debug("Yahoo chart %s 失敗（將嘗試備援）：%s", yahoo_sym, exc)

    d1 = start_date.strftime("%Y%m%d")
    d2 = end_date.strftime("%Y%m%d")
    try:
        raw_csv = _http_get_text(
            URL_STOOQ_CSV.format(sym=urllib.parse.quote(stooq_sym), d1=d1, d2=d2),
            timeout=timeout,
        )
        bars = parse_stooq_csv(raw_csv)
        if bars:
            return bars, [], "stooq"
    except (urllib.error.URLError, ValueError, OSError) as exc:
        logger.warning("Stooq %s 取得失敗：%s", stooq_sym, exc)
    return [], [], None


def us_effective_drag_pct(asset_class, ter_pct, tracking_error_pct, dividend_yield_pct):
    """
    依 Agent 01 + Agent 03 審查規則計算美股實質年化拖累：
    - 股票與 REITs ETF：TER + 30% 股息預扣稅 + |Tracking Error|
    - 債券與商品 ETF：投資組合利息或無股息免 30% 預扣稅 → TER + |Tracking Error|
    """
    ter = float(ter_pct or 0.0)
    te = abs(float(tracking_error_pct or 0.0))
    tax_drag = 0.30 * float(dividend_yield_pct or 0.0) if asset_class in ("股票", "REITs不動產") else 0.0
    return round(ter + tax_drag + te, 3)


def _us_asset_metrics(bars):
    """沿用 el.compute_metrics 計算指標，但成交值換算為「億美元」(turnover / 1e8 與台股億元尺度同量級)。"""
    m = el.compute_metrics(bars)
    return m


def _benchmark_metrics(cur, index_name=SOX_INDEX_NAME):
    rows = [
        (r["trade_date"], r["close_index"])
        for r in cur.execute("SELECT trade_date, close_index FROM index_price_history WHERE index_name = ? ORDER BY trade_date", (index_name,))
    ]
    if not rows:
        return None, []
    m = el.compute_metrics([(d, c, None, None) for d, c in rows])
    closes = [c for _d, c in rows]
    r20 = el._returns(closes[-21:])
    m["vol_20d"] = round(el.statistics.pstdev(r20) * el.math.sqrt(el.TRADING_DAYS) * 100, 2) if len(r20) >= 15 else None
    return m, rows


def _us_facts_for(etf, m, bench, corr_core, corr_bench, beta, div_yield_pct, drag_pct):
    is_taxed = etf.get("asset_class") in ("股票", "REITs不動產")
    tax_note = f"含 30% 股息預扣稅估算總拖累 {drag_pct:.2f}%" if is_taxed else f"債券/商品免 30% 預扣稅，估計年拖累 {drag_pct:.2f}%"
    return {
        "a1": f"美股掛牌 {etf.get('asset_class', '')} ETF｜近 12 月現金配息率 {('%.2f%%' % div_yield_pct) if div_yield_pct is not None else 'N/A'}",
        "a2": f"最大單一持股 {_sg(etf.get('max_single'), 1, '%').lstrip('+')}、前十大 {_sg(etf.get('top10'), 1, '%').lstrip('+')}（人工維護）",
        "a3": f"近 1 年價格報酬 {_sg(m.get('ret_1y'), 1, '%')}、波動度 {_sg(m.get('vol_ann'), 1, '%').lstrip('+')}、最大回撤 {_sg(m.get('mdd'), 1, '%')}",
        "a4": f"費用率 {('%.3f%%' % etf['ter']) if etf.get('ter') is not None else 'N/A'}（{tax_note}）、20 日均成交值 {('%.2f 億美元' % m['turnover_20d_billion']) if m.get('turnover_20d_billion') else 'N/A'}",
        "a5": ("美股核心基準，不評互補性" if etf.get("code") in US_CORE_ETFS else f"與 VOO 日報酬相關係數 {('%.2f' % corr_core) if corr_core is not None else 'N/A'}"),
        "b1": f"S&P 500 (VOO) 相對 60 日均線 {_sg((bench or {}).get('vs_ma60_pct'), 1, '%')}、近 20 日波動 {_sg((bench or {}).get('vol_20d'), 1, '%').lstrip('+')}",
        "b2": f"20 日均成交值 {('%.2f 億美元' % m['turnover_20d_billion']) if m.get('turnover_20d_billion') else 'N/A'}（公開行情估算）",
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


def _update_index_macro(cur, rows, metric_code, label):
    if not rows:
        return None
    obs_date, obs_close = rows[-1]
    prev_val = rows[-2][1] if len(rows) >= 2 else None
    mom_pct = round((obs_close / prev_val - 1.0) * 100.0, 2) if prev_val else None
    yoy_pct = None
    if len(rows) > 250 and rows[-251][1]:
        yoy_pct = round((obs_close / rows[-251][1] - 1.0) * 100.0, 2)
    cur.execute(
        "DELETE FROM macro_observations WHERE metric_code = ? AND period_covered <= ? AND revision_version NOT LIKE 'live%'",
        (metric_code, obs_date),
    )
    now = now_iso()
    rev = "live (公開日線行情)"
    existing = cur.execute(
        "SELECT 1 FROM macro_observations WHERE metric_code = ? AND period_covered = ? AND revision_version = ?",
        (metric_code, obs_date, rev),
    ).fetchone()
    note = f"{label} ({obs_date}) 由公開每日收盤行情自動更新"
    if not existing:
        cur.execute(
            """INSERT INTO macro_observations
               (metric_code, period_covered, release_date, fetched_at, raw_value, cleaned_value, prev_value, mom_pct, yoy_pct, quality_grade, observation_type, revision_version, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'B', 'DIRECT_STAT', ?, ?)""",
            (metric_code, obs_date, obs_date, now, obs_close, obs_close, prev_val, mom_pct, yoy_pct, rev, note),
        )
    else:
        cur.execute(
            """UPDATE macro_observations SET raw_value = ?, cleaned_value = ?, prev_value = ?, mom_pct = ?, yoy_pct = ?, fetched_at = ?, notes = ?
               WHERE metric_code = ? AND period_covered = ? AND revision_version = ?""",
            (obs_close, obs_close, prev_val, mom_pct, yoy_pct, now, note, metric_code, obs_date, rev),
        )
    return {"date": obs_date, "close": obs_close, "yoy_pct": yoy_pct}


def _update_sox_macro(cur, sox_rows):
    return _update_index_macro(cur, sox_rows, SOX_METRIC_CODE, "費城半導體指數")


def apply_live_us_etf(conn=None, today=None, fetch_enabled=True, fetcher=None):
    """
    補抓美股 ETF 與費半 (SOX) 公開日線行情並更新指標與雙軌評分。
    僅處理已有歷史行情之美股 ETF，若完全離線且無歷史資料則安全回傳 {"applied": False}。
    """
    from db import get_connection

    today = today or date.today()
    start_date = today - timedelta(days=540)
    ym = f"{today.year}{today.month:02d}"
    own = conn is None
    conn = conn or get_connection()
    fetch_fn = fetcher or fetch_us_symbol

    try:
        cur = conn.cursor()
        us_codes = [r[0] for r in cur.execute("SELECT etf_code FROM etf_master WHERE listing_market = 'US' ORDER BY etf_code")]
        if not us_codes:
            return {"applied": False, "reason": "無美股 ETF 主檔", "etfs": 0}

        fetched_count = 0
        fetch_failures = 0
        if fetch_enabled:
            today_str = today.isoformat()
            done = {(r["etf_code"], r["ym"]): r["fetched_at"] for r in cur.execute("SELECT etf_code, ym, fetched_at FROM etf_history_fetch")}
            targets = (
                [(c, c, f"{c.lower()}.us") for c in us_codes]
                + [
                    ("_SOX", SOX_YAHOO_SYMBOL, SOX_STOOQ_SYMBOL),
                    ("_DXY", DXY_YAHOO_SYMBOL, DXY_STOOQ_SYMBOL),
                ]
            )
            us_div_rows = 0
            for key, y_sym, s_sym in targets:
                last_at = done.get((key, ym))
                if last_at and str(last_at)[:10] >= today_str:
                    continue
                try:
                    bars, divs, src = fetch_fn(y_sym, s_sym, start_date, today)
                    if not bars:
                        fetch_failures += 1
                        continue
                    now = now_iso()
                    if key == "_SOX":
                        cur.executemany(
                            "INSERT OR REPLACE INTO index_price_history VALUES (?,?,?)",
                            [(SOX_INDEX_NAME, d, c) for d, c, _v, _t in bars],
                        )
                    elif key == "_DXY":
                        cur.executemany(
                            "INSERT OR REPLACE INTO index_price_history VALUES (?,?,?)",
                            [(DXY_INDEX_NAME, d, c) for d, c, _v, _t in bars],
                        )
                    else:
                        cur.executemany(
                            "INSERT OR REPLACE INTO etf_price_history VALUES (?,?,?,?,?,?)",
                            [(key, d, c, v, t, "US") for d, c, v, t in bars],
                        )
                        if divs:
                            cur.executemany(
                                "INSERT OR REPLACE INTO etf_dividends VALUES (?,?,?,?,?)",
                                [(key, ex_dt, amt, "US", now) for ex_dt, amt in divs],
                            )
                            us_div_rows += len(divs)
                    cur.execute("INSERT OR REPLACE INTO etf_history_fetch VALUES (?,?,?,?,?)", (key, ym, "US", now, len(bars)))
                    conn.commit()
                    fetched_count += 1
                except Exception as exc:  # noqa: BLE001
                    fetch_failures += 1
                    logger.warning("美股即時行情擷取失敗 %s：%s: %s", key, type(exc).__name__, exc)
            if us_div_rows:
                cur.execute(
                    "INSERT OR REPLACE INTO etf_dividend_fetch VALUES (?,?,?,?,?)",
                    ("US", start_date.isoformat(), today_str, now_iso(), us_div_rows),
                )
                conn.commit()

        sox_rows = [
            (r["trade_date"], r["close_index"])
            for r in cur.execute("SELECT trade_date, close_index FROM index_price_history WHERE index_name = ? ORDER BY trade_date", (SOX_INDEX_NAME,))
        ]
        sox_info = _update_sox_macro(cur, sox_rows) if sox_rows else None
        dxy_rows = [
            (r["trade_date"], r["close_index"])
            for r in cur.execute("SELECT trade_date, close_index FROM index_price_history WHERE index_name = ? ORDER BY trade_date", (DXY_INDEX_NAME,))
        ]
        dxy_info = _update_index_macro(cur, dxy_rows, DXY_METRIC_CODE, "ICE 美元指數 (DXY)") if dxy_rows else None

        series = {c: el._series(cur, c) for c in us_codes}
        series = {c: s for c, s in series.items() if s}
        if not series:
            conn.commit()
            return {"applied": False, "reason": "無美股 ETF 歷史行情", "etfs": 0, "sox": sox_info, "dxy": dxy_info, "fetch_failures": fetch_failures}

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
            div_yield = dv.get("dividend_yield_pct") if has_divs else (dm["dividend_yield_pct"] if dm else None)
            drag_pct = us_effective_drag_pct(mst["asset_class"], mst["total_expense_ratio_pct"], mst["tracking_error_pct"], div_yield)

            etf = {
                "code": code,
                "asset_class": mst["asset_class"],
                "equity": mst["asset_class"] == "股票",
                "is_leveraged": bool(mst["is_leveraged_or_inverse"]),
                "ter": drag_pct,
                "raw_ter": mst["total_expense_ratio_pct"],
                "tracking_error": mst["tracking_error_pct"],
                "spread_bps": dm["bid_ask_spread_bps"] if dm else None,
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
                       dividend_yield_pct = COALESCE(?, dividend_yield_pct),
                       return_1y_total_pct = COALESCE(?, return_1y_total_pct),
                       return_price_only_1y_pct = ?, annualized_volatility_pct = ?, max_drawdown_pct = ?,
                       beta_vs_market = ?, corr_us_stock = ?, metrics_source = 'live'
                   WHERE etf_code = ?""",
                (
                    m["last_date"],
                    m["last_close"],
                    m["change_pct"],
                    m["volume_shares"],
                    m["turnover_twd"],
                    dv.get("dividend_yield_pct"),
                    dv.get("ret_1y_total"),
                    m.get("ret_1y"),
                    m.get("vol_ann"),
                    m.get("mdd"),
                    beta,
                    corr_voo,
                    code,
                ),
            )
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
        return {"applied": True, "etfs": updated, "fetched": fetched_count, "fetch_failures": fetch_failures, "sox": sox_info, "dxy": dxy_info}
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
    自動產生並寫入每週報告、每月報告與重大事件報告（取代 2026-11-21 舊手寫範本）。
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

        macros = _latest_macro_map(cur, ("TW_TAIEX_INDEX", SOX_METRIC_CODE, DXY_METRIC_CODE, "US_10Y_YIELD"))
        taiex_v = _num((macros.get("TW_TAIEX_INDEX") or {}).get("cleaned_value"))
        sox_v = _num((macros.get("INTL_SOX_INDEX") or {}).get("cleaned_value"))
        dxy_v = _num((macros.get("INTL_DXY") or {}).get("cleaned_value"))
        us10y_v = _num((macros.get("US_10Y_YIELD") or {}).get("cleaned_value"))
        macro_parts = []
        if taiex_v is not None:
            macro_parts.append(f"加權指數 {taiex_v:,.2f}")
        if sox_v is not None:
            macro_parts.append(f"費半 {sox_v:,.2f}")
        if dxy_v is not None:
            macro_parts.append(f"DXY {dxy_v:.2f}")
        if us10y_v is not None:
            macro_parts.append(f"美債10Y {us10y_v:.2f}%")
        macro_line = "｜".join(macro_parts) if macro_parts else "總經指標持續同步中"

        tw_rows = [r for r in rows if r["market"] == "TW"]
        us_rows = [r for r in rows if r["market"] == "US"]
        core_rows = [r for r in rows if not r["leveraged"]]
        src_note = "TWSE/TPEx 官方 OpenAPI、Yahoo Finance/Stooq 公開日線與 FRED 總經數據；本報告由機械式規則自動產生"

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
            "q5_negative_impacts": "若美債 10Y 殖利率維持高檔或美元指數 DXY 走強，高波動科技型與槓桿型 ETF 需留意回撤耗損風險。",
            "q6_next_watch": "1. 觀察美債 10Y 與 DXY 是否轉弱以減輕成長股估值壓力；2. 追蹤台美核心市值型 ETF 與費半指數趨勢同步性。",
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
            "q5_negative_impacts": "美股股票／REITs ETF 已計入 30% 股息預扣稅年拖累，高殖利率標的仍須防範「賺配息、賠價差」。",
            "q6_next_watch": "1. 追蹤下月台股除權息與配息率變化；2. 檢視美債殖利率與總經循環對股債相關係數的影響。",
            "q7_invalidation": "若股債出現同步急跌且美元指數大幅飆升，代表流動性緊縮情境升溫，需提高現金防禦比重。",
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
            "q6_next_watch": "觀察隔日費半、美債 10Y 殖利率及外資期現貨籌碼是否延續同方向變動。",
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
