"""
長天期台股模擬投資組合經理 — 市場快照與大盤序列資料層 (Paper Portfolio Market Data Collector)

職責：
- 從 SQLite 官方資料表（`etf_daily_metrics`、`etf_price_history`、`live_stock_quotes`、`etf_dividends` 等）
  收集最新大盤指數、三大法人、追蹤標的收盤價、ETF 評分、除息紀錄與總經指標。
- 若本機 SQLite 缺表或日期落後 `docs/data.json`，自動以 `docs/data.json` 雙軌補齊。
"""
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import now_tw  # noqa: E402
from data_health import STALE_BUSINESS_DAYS, business_days_between, parse_date  # noqa: E402
from db import get_connection  # noqa: E402
from live_pulse import to_iso_date  # noqa: E402

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DATA_JSON_PATH = os.path.join(BASE_DIR, "docs", "data.json")
CORE_UNIVERSE = ("0050", "006208", "0052", "2330", "0056", "00878", "00919", "00713", "00891")
CORE_STOCK_CODES = ("2330", "2454", "2317", "2308")
TRACKED_MACRO_CODES = (
    "US_10Y_YIELD",
    "US_FED_RATE_UPPER",
    "INTL_VIX",
    "INTL_USD_BROAD",
    "TW_USD_TWD",
    "TW_NDC_SCORE",
    "TW_TAIEX_INDEX",
)
US_SEMI_PROXY_CODE = "SMH"
US_SEMI_METRIC_CODE = "US_ETF_SMH"


def _safe_query(conn, sql, params=()):
    """容錯查詢 SQLite（舊資料庫缺表時回傳空清單而不中斷流程）。"""
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    except sqlite3.OperationalError:
        return []


def _collect_from_sqlite(conn):
    """從 SQLite 收集台股 ETF、核心個股、除息、大盤與法人資料。"""
    prices, names, leveraged_codes, dividends, tracked_assets, dates_seen = {}, {}, set(), [], {}, []

    etf_rows = _safe_query(
        conn,
        """
        SELECT m.etf_code, m.etf_name, m.is_leveraged_or_inverse, m.asset_class,
               d.trade_date, d.close_price, d.change_pct, d.dividend_yield_pct, d.return_1y_total_pct,
               s.total_score_a_long_term, s.conclusion_a_long_term,
               s.total_score_b_short_mid, s.conclusion_b_short_mid
        FROM etf_master m
        LEFT JOIN etf_daily_metrics d ON m.etf_code = d.etf_code
        LEFT JOIN etf_dual_scores s ON m.etf_code = s.etf_code
        WHERE m.listing_market = 'TW'
        """,
    )
    for r in etf_rows:
        code = r["etf_code"]
        names[code] = r["etf_name"]
        if r.get("is_leveraged_or_inverse"):
            leveraged_codes.add(code)
        dt = to_iso_date(r.get("trade_date"))
        if r.get("close_price") and float(r["close_price"]) > 0:
            prices[code] = float(r["close_price"])
        if dt:
            dates_seen.append(dt)
        tracked_assets[code] = {
            "ticker": code, "name": r["etf_name"], "asset_type": "ETF", "trade_date": dt,
            "close_price": r.get("close_price"), "change_pct": r.get("change_pct"),
            "dividend_yield_pct": r.get("dividend_yield_pct"), "return_1y_total_pct": r.get("return_1y_total_pct"),
            "score_a": r.get("total_score_a_long_term"), "conclusion_a": r.get("conclusion_a_long_term"),
            "score_b": r.get("total_score_b_short_mid"), "conclusion_b": r.get("conclusion_b_short_mid"),
        }

    hist_rows = _safe_query(
        conn,
        """
        SELECT p.etf_code, p.trade_date, p.close_price
        FROM etf_price_history p
        INNER JOIN (SELECT etf_code, MAX(trade_date) AS max_d FROM etf_price_history GROUP BY etf_code) m
        ON p.etf_code = m.etf_code AND p.trade_date = m.max_d
        """,
    )
    for r in hist_rows:
        code, dt = r["etf_code"], to_iso_date(r.get("trade_date"))
        if dt and r.get("close_price") and float(r["close_price"]) > 0:
            prev_dt = (tracked_assets.get(code) or {}).get("trade_date") or ""
            if dt >= prev_dt:
                prices[code] = float(r["close_price"])
                dates_seen.append(dt)
                if code in tracked_assets:
                    tracked_assets[code]["close_price"] = float(r["close_price"])
                    tracked_assets[code]["trade_date"] = dt

    quote_rows = _safe_query(
        conn,
        f"""
        SELECT q.company_code, q.trade_date, q.close_price, q.change_pct
        FROM live_stock_quotes q
        INNER JOIN (SELECT company_code, MAX(trade_date) AS max_d FROM live_stock_quotes GROUP BY company_code) m
        ON q.company_code = m.company_code AND q.trade_date = m.max_d
        WHERE q.company_code IN ({','.join('?' * len(CORE_STOCK_CODES))})
        """,
        CORE_STOCK_CODES,
    )
    for r in quote_rows:
        code, dt = r["company_code"], to_iso_date(r.get("trade_date"))
        if r.get("close_price") and float(r["close_price"]) > 0:
            prices[code] = float(r["close_price"])
        if dt:
            dates_seen.append(dt)
        tracked_assets.setdefault(code, {"ticker": code, "name": code, "asset_type": "STOCK"}).update({
            "trade_date": dt, "close_price": r.get("close_price"), "change_pct": r.get("change_pct"),
        })

    fund_rows = _safe_query(
        conn,
        f"""
        SELECT company_code, company_name, rev_yoy_pct, cum_rev_yoy_pct, pe_ratio, pb_ratio,
               dividend_yield, foreign_net_shares, itc_net_shares, total_3insti_net_shares, insti_trade_date
        FROM live_company_fundamentals
        WHERE company_code IN ({','.join('?' * len(CORE_STOCK_CODES))})
        ORDER BY data_ym DESC
        """,
        CORE_STOCK_CODES,
    )
    seen_fund = set()
    for r in fund_rows:
        code = r["company_code"]
        if code in seen_fund:
            continue
        seen_fund.add(code)
        names[code] = r["company_name"]
        tracked_assets.setdefault(code, {"ticker": code, "name": code, "asset_type": "STOCK"}).update({
            "name": r["company_name"], "rev_yoy_pct": r.get("rev_yoy_pct"), "cum_rev_yoy_pct": r.get("cum_rev_yoy_pct"),
            "pe_ratio": r.get("pe_ratio"), "pb_ratio": r.get("pb_ratio"), "dividend_yield_pct": r.get("dividend_yield"),
            "foreign_net_shares": r.get("foreign_net_shares"), "itc_net_shares": r.get("itc_net_shares"),
            "insti_trade_date": to_iso_date(r.get("insti_trade_date")),
        })

    for r in _safe_query(conn, "SELECT etf_code, ex_date, cash_per_unit FROM etf_dividends ORDER BY ex_date"):
        ex_iso = to_iso_date(r.get("ex_date"))
        if ex_iso and r.get("cash_per_unit"):
            dividends.append((r["etf_code"], ex_iso, float(r["cash_per_unit"])))

    market_index = {}
    for r in _safe_query(conn, "SELECT index_name, trade_date, close_index, change_pct FROM live_market_indices WHERE index_name IN ('發行量加權股價指數', '發行量加權股價報酬指數')"):
        dt, nm = to_iso_date(r.get("trade_date")), r["index_name"]
        if dt and (nm not in market_index or dt >= (market_index[nm].get("trade_date") or "")):
            market_index[nm] = {"trade_date": dt, "close_index": r.get("close_index"), "change_pct": r.get("change_pct")}
            dates_seen.append(dt)

    flow_rows = _safe_query(
        conn,
        """
        SELECT period_label, foreign_net_billion, itc_net_billion, dealer_prop_billion,
               dealer_hedge_billion, total_3insti_billion, foreign_futures_oi_contracts, margin_balance_billion
        FROM institutional_flows WHERE period_type = 'DAILY' ORDER BY period_label DESC LIMIT 5
        """,
    )
    macro_map = {}
    for r in _safe_query(
        conn,
        f"""
        SELECT m.metric_code, d.metric_name, m.period_covered, m.cleaned_value, m.yoy_pct, d.unit, m.revision_version
        FROM macro_observations m JOIN data_dictionary d ON m.metric_code = d.metric_code
        WHERE m.metric_code IN ({','.join('?' * len(TRACKED_MACRO_CODES))})
        ORDER BY m.period_covered DESC, CASE WHEN m.revision_version LIKE 'live%' THEN 0 ELSE 1 END
        """,
        TRACKED_MACRO_CODES,
    ):
        mc = r["metric_code"]
        if mc not in macro_map:
            macro_map[mc] = {
                "metric_code": mc, "name": r["metric_name"], "period": r["period_covered"],
                "value": r["cleaned_value"], "yoy_pct": r["yoy_pct"], "unit": r["unit"],
            }

    # 合法授權美股半導體 ETF 代理指標 (SMH，取代已斷源之 INTL_SOX_INDEX)
    smh_rows = _safe_query(
        conn,
        """
        SELECT d.trade_date, d.close_price, d.change_pct, d.return_price_only_1y_pct, d.metrics_source, s.score_source
        FROM etf_daily_metrics d
        LEFT JOIN etf_dual_scores s ON d.etf_code = s.etf_code
        WHERE d.etf_code = ?
        LIMIT 1
        """,
        (US_SEMI_PROXY_CODE,),
    )
    if smh_rows:
        sr = smh_rows[0]
        smh_dt = to_iso_date(sr.get("trade_date"))
        if sr.get("close_price") is not None:
            macro_map[US_SEMI_METRIC_CODE] = {
                "metric_code": US_SEMI_METRIC_CODE,
                "name": "美股半導體 ETF (SMH)",
                "period": smh_dt or "",
                "value": float(sr["close_price"]),
                "change_pct": sr.get("change_pct"),
                "yoy_pct": sr.get("return_price_only_1y_pct"),
                "unit": "USD",
                "metrics_source": sr.get("metrics_source") or sr.get("score_source") or "seed",
            }

    return {
        "prices": prices, "names": names, "leveraged_codes": leveraged_codes, "dividends": dividends,
        "tracked_assets": tracked_assets, "dates_seen": dates_seen, "market_index": market_index,
        "flow_rows": flow_rows, "macro_map": macro_map,
    }


def _merge_from_data_json(bucket, data_json_path):
    """用 docs/data.json 補齊本機 SQLite 缺少或較舊的欄位。"""
    if not data_json_path or not os.path.exists(data_json_path):
        return
    try:
        with open(data_json_path, "r", encoding="utf-8") as f:
            dj = json.load(f)
    except Exception:  # noqa: BLE001 — fallback 失敗不影響主流程
        return

    prices, names = bucket["prices"], bucket["names"]
    leveraged_codes, tracked_assets, dates_seen = bucket["leveraged_codes"], bucket["tracked_assets"], bucket["dates_seen"]
    market_index, macro_map = bucket["market_index"], bucket["macro_map"]

    for e in (dj.get("etf_center") or {}).get("etfs") or []:
        if e.get("listing_market") != "TW":
            continue
        code = e["etf_code"]
        names.setdefault(code, e.get("etf_name", code))
        if e.get("is_leveraged_or_inverse"):
            leveraged_codes.add(code)
        live = e.get("live") or {}
        dt = to_iso_date(live.get("last_date") or e.get("trade_date"))
        px = live.get("last_close") or e.get("close_price")
        cur_dt = (tracked_assets.get(code) or {}).get("trade_date") or ""
        if dt and px and float(px) > 0 and (code not in prices or dt > cur_dt):
            prices[code] = float(px)
            dates_seen.append(dt)
            tracked_assets.setdefault(code, {"ticker": code, "asset_type": "ETF"}).update({
                "name": e.get("etf_name", code), "trade_date": dt, "close_price": float(px),
                "change_pct": live.get("change_pct") if live.get("change_pct") is not None else e.get("change_pct"),
                "dividend_yield_pct": live.get("dividend_yield_pct") if live.get("dividend_yield_pct") is not None else e.get("dividend_yield_pct"),
                "return_1y_total_pct": live.get("ret_1y_total") if live.get("ret_1y_total") is not None else e.get("return_1y_total_pct"),
                "score_a": e.get("total_score_a_long_term"), "conclusion_a": e.get("conclusion_a_long_term"),
                "score_b": e.get("total_score_b_short_mid"), "conclusion_b": e.get("conclusion_b_short_mid"),
            })

    for c in dj.get("live_top_companies") or []:
        code = c.get("company_code")
        if code in CORE_STOCK_CODES:
            names.setdefault(code, c.get("company_name", code))
            inst_dt = to_iso_date(c.get("insti_trade_date"))
            cur_inst_dt = (tracked_assets.get(code) or {}).get("insti_trade_date") or ""
            if inst_dt and inst_dt > cur_inst_dt:
                tracked_assets.setdefault(code, {"ticker": code, "asset_type": "STOCK"}).update({
                    "name": c.get("company_name", code), "rev_yoy_pct": c.get("rev_yoy_pct"),
                    "cum_rev_yoy_pct": c.get("cum_rev_yoy_pct"), "pe_ratio": c.get("pe_ratio"),
                    "pb_ratio": c.get("pb_ratio"), "dividend_yield_pct": c.get("dividend_yield"),
                    "foreign_net_shares": c.get("foreign_net_shares"), "itc_net_shares": c.get("itc_net_shares"),
                    "insti_trade_date": inst_dt,
                })

    for r in dj.get("live_indices") or []:
        nm = r.get("index_name")
        if nm in ("發行量加權股價指數", "發行量加權股價報酬指數"):
            dt = to_iso_date(r.get("trade_date"))
            if dt and (nm not in market_index or dt > (market_index[nm].get("trade_date") or "")):
                market_index[nm] = {"trade_date": dt, "close_index": r.get("close_index"), "change_pct": r.get("change_pct")}
                dates_seen.append(dt)

    dj_flows = [r for r in (dj.get("institutional_flows") or []) if r.get("period_type") == "DAILY"]
    if dj_flows:
        dj_latest = max(dj_flows, key=lambda r: r.get("period_label") or "")
        db_latest = bucket["flow_rows"][0]["period_label"] if bucket["flow_rows"] else ""
        if (dj_latest.get("period_label") or "") > db_latest:
            bucket["flow_rows"] = sorted(dj_flows, key=lambda r: r.get("period_label") or "", reverse=True)[:5]

    for m in dj.get("macro_latest") or []:
        mc = m.get("metric_code")
        if mc in TRACKED_MACRO_CODES:
            per = str(m.get("period_covered") or "")
            if mc not in macro_map or per > str(macro_map[mc].get("period") or ""):
                macro_map[mc] = {
                    "metric_code": mc, "name": m.get("metric_name"), "period": per,
                    "value": m.get("cleaned_value"), "yoy_pct": m.get("yoy_pct"), "unit": m.get("unit"),
                }

    for e in (dj.get("etf_center") or {}).get("etfs") or []:
        if e.get("etf_code") == US_SEMI_PROXY_CODE:
            live = e.get("live") or {}
            dt = to_iso_date(live.get("last_date") or e.get("trade_date"))
            px = live.get("last_close") if live.get("last_close") is not None else e.get("close_price")
            cur_dt = str((macro_map.get(US_SEMI_METRIC_CODE) or {}).get("period") or "")
            if dt and px is not None and (US_SEMI_METRIC_CODE not in macro_map or dt > cur_dt):
                macro_map[US_SEMI_METRIC_CODE] = {
                    "metric_code": US_SEMI_METRIC_CODE,
                    "name": "美股半導體 ETF (SMH)",
                    "period": dt,
                    "value": float(px),
                    "change_pct": live.get("change_pct") if live.get("change_pct") is not None else e.get("change_pct"),
                    "yoy_pct": live.get("ret_1y") if live.get("ret_1y") is not None else e.get("return_price_only_1y_pct"),
                    "unit": "USD",
                    "metrics_source": e.get("metrics_source") or e.get("score_source") or "seed",
                }
            break


def collect_market_snapshot(conn=None, data_json_path=DEFAULT_DATA_JSON_PATH, core_universe=CORE_UNIVERSE):
    """從 SQLite 與 docs/data.json 雙軌彙整最新台股模擬投組所需的完整市場快照。"""
    own_conn = conn is None
    if own_conn:
        conn = get_connection()
    try:
        bucket = _collect_from_sqlite(conn)
    finally:
        if own_conn:
            conn.close()

    _merge_from_data_json(bucket, data_json_path)
    dates_seen = bucket["dates_seen"]
    as_of_date = max(dates_seen) if dates_seen else now_tw().date().isoformat()
    smh_entry = bucket["macro_map"].get(US_SEMI_METRIC_CODE)
    if smh_entry:
        smh_dt = to_iso_date(smh_entry.get("period"))
        lag = business_days_between(parse_date(smh_dt), parse_date(as_of_date)) if smh_dt else 999
        smh_entry["is_fresh"] = (smh_entry.get("metrics_source") == "live") and (lag <= STALE_BUSINESS_DAYS)
        smh_entry["lag_business_days"] = lag if smh_dt else None
    core_list = [bucket["tracked_assets"][c] for c in core_universe if c in bucket["tracked_assets"]]

    return {
        "as_of_date": as_of_date,
        "prices": bucket["prices"],
        "names": bucket["names"],
        "leveraged_codes": sorted(bucket["leveraged_codes"]),
        "dividends": bucket["dividends"],
        "market_index": bucket["market_index"],
        "institutional_flows_5d": [
            {
                "date": r.get("period_label"),
                "foreign_billion": r.get("foreign_net_billion"),
                "itc_billion": r.get("itc_net_billion"),
                "dealer_billion": round(float(r.get("dealer_prop_billion") or 0) + float(r.get("dealer_hedge_billion") or 0), 2),
                "total_billion": r.get("total_3insti_billion"),
                "futures_oi": r.get("foreign_futures_oi_contracts"),
                "margin_billion": r.get("margin_balance_billion"),
            }
            for r in bucket["flow_rows"]
        ],
        "tracked_assets": core_list,
        "macro_highlights": list(bucket["macro_map"].values()),
        "regime_inputs": collect_regime_inputs(
            conn=None if own_conn else conn,
            data_json_path=data_json_path,
            macro_map=bucket["macro_map"],
            flow_rows=bucket["flow_rows"],
        ),
    }


def collect_taiex_series(conn=None, data_json_path=DEFAULT_DATA_JSON_PATH, limit=260):
    """彙整「發行量加權股價指數」每日收盤走勢，正規化為 ISO 日期並依日期遞增排序。"""
    by_date = {}
    own_conn = conn is None
    if own_conn:
        try:
            conn = get_connection()
        except Exception:  # noqa: BLE001
            conn = None

    if conn is not None:
        try:
            for table in ("index_price_history", "live_market_indices"):
                for r in _safe_query(conn, f"SELECT trade_date AS dt, close_index AS val FROM {table} WHERE index_name = '發行量加權股價指數'"):
                    iso, val = to_iso_date(r.get("dt")), r.get("val")
                    if iso and val is not None and float(val) > 0:
                        by_date[iso] = round(float(val), 2)
        finally:
            if own_conn:
                conn.close()

    if data_json_path and os.path.exists(data_json_path):
        try:
            with open(data_json_path, "r", encoding="utf-8") as f:
                dj = json.load(f)
            for r in dj.get("live_indices") or []:
                if r.get("index_name") == "發行量加權股價指數":
                    iso, val = to_iso_date(r.get("trade_date")), r.get("close_index")
                    if iso and val is not None and float(val) > 0 and iso not in by_date:
                        by_date[iso] = round(float(val), 2)
            for pt in (dj.get("paper_portfolio") or {}).get("taiex_series") or []:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    iso = to_iso_date(pt[0])
                    if iso and pt[1] and float(pt[1]) > 0 and iso not in by_date:
                        by_date[iso] = round(float(pt[1]), 2)
        except Exception:  # noqa: BLE001
            pass

    ordered = sorted(by_date.items())
    if limit and len(ordered) > limit:
        ordered = ordered[-limit:]
    return [[d, v] for d, v in ordered]


def _apply_known_etf_splits(date_price_pairs, ticker, known_splits=(("0050", "2025-06-18", 4.0), ("0052", "2025-11-26", 7.0))):
    """將早於已知分割生效日的歷史收盤價向後對齊至目前股本口徑，避免動能指標誤判分割缺口。"""
    code = str(ticker or "").upper()
    splits = [(sd, float(r)) for t, sd, r in known_splits if str(t).upper() == code and float(r) > 0]
    if not splits or not date_price_pairs:
        return list(date_price_pairs)
    latest_d = date_price_pairs[-1][0]
    active_splits = [(sd, r) for sd, r in splits if sd <= latest_d]
    if not active_splits:
        return list(date_price_pairs)
    out = []
    for d, px in date_price_pairs:
        adj = float(px)
        for sd, r in active_splits:
            if d < sd:
                adj = adj / r
        out.append((d, round(adj, 4)))
    return out


def collect_regime_inputs(
    conn=None,
    data_json_path=DEFAULT_DATA_JSON_PATH,
    macro_map=None,
    flow_rows=None,
    taiex_series=None,
):
    """
    收集 v2 Regime 訊號所需之歷史序列（完全離線、SQLite 與 docs/data.json 雙軌補齊）：
    - taiex_closes: 最近 130 日加權收盤
    - vix: 最新 VIX 值
    - dgs10_series: 最近 25 筆美債 10Y 殖利率
    - etf_closes: {"0050": [...], "0052": [...], "00713": [...]}（已對齊分割口徑）
    - foreign_flows_5d: 最近 5 日 TWSE BFI82U 外資買賣超（億元，供 shadow mode 記錄）
    """
    etf_codes = ("0050", "0052", "00713")
    etf_by_date = {c: {} for c in etf_codes}
    dgs10_by_date = {}
    vix_val = None
    flows_out = []

    own_conn = conn is None
    if own_conn:
        try:
            conn = get_connection()
        except Exception:  # noqa: BLE001
            conn = None

    try:
        if taiex_series is None:
            taiex_series = collect_taiex_series(conn=conn, data_json_path=data_json_path, limit=130)

        if conn is not None:
            for code in etf_codes:
                for r in _safe_query(
                    conn,
                    "SELECT trade_date, close_price FROM etf_price_history WHERE etf_code = ? ORDER BY trade_date DESC LIMIT 90",
                    (code,),
                ):
                    iso = to_iso_date(r.get("trade_date"))
                    px = r.get("close_price")
                    if iso and px is not None and float(px) > 0:
                        etf_by_date[code][iso] = float(px)

            for r in _safe_query(
                conn,
                """
                SELECT period_covered, cleaned_value
                FROM macro_observations
                WHERE metric_code = 'US_10Y_YIELD'
                ORDER BY period_covered DESC LIMIT 25
                """,
            ):
                per = str(r.get("period_covered") or "").strip()
                val = r.get("cleaned_value")
                if per and val is not None:
                    dgs10_by_date[per] = float(val)

            if macro_map is None:
                vrows = _safe_query(
                    conn,
                    """
                    SELECT cleaned_value FROM macro_observations
                    WHERE metric_code = 'INTL_VIX'
                    ORDER BY period_covered DESC LIMIT 1
                    """,
                )
                if vrows and vrows[0].get("cleaned_value") is not None:
                    vix_val = float(vrows[0]["cleaned_value"])

            if flow_rows is None:
                flow_rows = _safe_query(
                    conn,
                    """
                    SELECT period_label, foreign_net_billion
                    FROM institutional_flows
                    WHERE period_type = 'DAILY'
                    ORDER BY period_label DESC LIMIT 5
                    """,
                )
    finally:
        if own_conn and conn is not None:
            conn.close()

    if macro_map and isinstance(macro_map, dict):
        v_entry = macro_map.get("INTL_VIX") or {}
        if v_entry.get("value") is not None:
            vix_val = float(v_entry["value"])
        y_entry = macro_map.get("US_10Y_YIELD") or {}
        if y_entry.get("value") is not None and y_entry.get("period"):
            dgs10_by_date.setdefault(str(y_entry["period"]), float(y_entry["value"]))

    if data_json_path and os.path.exists(data_json_path):
        try:
            with open(data_json_path, "r", encoding="utf-8") as f:
                dj = json.load(f)
            for e in (dj.get("etf_center") or {}).get("etfs") or []:
                code = e.get("etf_code")
                if code not in etf_by_date:
                    continue
                curve = ((e.get("live") or {}).get("curve")) or []
                for pt in curve:
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        iso = to_iso_date(pt[0])
                        if iso and pt[1] is not None and float(pt[1]) > 0 and iso not in etf_by_date[code]:
                            etf_by_date[code][iso] = float(pt[1])
            ms = (dj.get("macro_series") or {}).get("US_10Y_YIELD") or []
            for pt in ms[-25:]:
                per = str(pt.get("period_covered") or "").strip()
                val = pt.get("cleaned_value")
                if per and val is not None and per not in dgs10_by_date:
                    dgs10_by_date[per] = float(val)
            if vix_val is None:
                for m in dj.get("macro_latest") or []:
                    if m.get("metric_code") == "INTL_VIX" and m.get("cleaned_value") is not None:
                        vix_val = float(m["cleaned_value"])
                        break
            if not flow_rows:
                dj_flows = [r for r in (dj.get("institutional_flows") or []) if r.get("period_type") == "DAILY"]
                flow_rows = sorted(dj_flows, key=lambda r: r.get("period_label") or "", reverse=True)[:5]
        except Exception:  # noqa: BLE001
            pass

    for r in flow_rows or []:
        fval = r.get("foreign_net_billion") if "foreign_net_billion" in r else r.get("foreign_billion")
        if fval is not None:
            dt = to_iso_date(r.get("period_label") or r.get("date")) or str(r.get("period_label") or r.get("date") or "")
            flows_out.append({"date": dt, "foreign_billion": float(fval)})

    etf_closes = {}
    for code in etf_codes:
        pairs = sorted(etf_by_date[code].items())[-90:]
        adj = _apply_known_etf_splits(pairs, code)
        etf_closes[code] = [px for _d, px in adj]

    taiex_closes = [float(pt[1]) for pt in (taiex_series or [])[-130:] if isinstance(pt, (list, tuple)) and len(pt) >= 2 and pt[1]]
    dgs10_series = [val for _per, val in sorted(dgs10_by_date.items())[-25:]]

    return {
        "taiex_closes": taiex_closes,
        "taiex_dates": [str(pt[0])[:10] for pt in (taiex_series or []) if isinstance(pt, (list, tuple)) and len(pt) >= 2],
        "vix": vix_val,
        "dgs10_series": dgs10_series,
        "etf_closes": etf_closes,
        "foreign_flows_5d": flows_out[:5],
    }
