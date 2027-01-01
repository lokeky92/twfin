"""
情境條件監控：把三個手寫情境 (樂觀／中性／悲觀) 的「成立條件」中可量化的部分，逐條用最新資料判定「成立／未成立／無資料」。

取代「樂觀 30%／中性 50%／悲觀 20%」這種撰寫者主觀設定的機率 — 那些數字沒有任何資料依據，這裡不產生機率，只回答：
「情境文字裡寫的條件，現在有幾條成立？」。

規則：
- 美元條件改接 FRED 官方免費序列「廣義美元指數 DTWEXBGS (INTL_USD_BROAD)」，依 2006-01=100 口徑合理校準門檻
  （<122 偏弱、122~126 中性、>126 偏強），不再依賴已斷源的 ICE DXY。
- 半導體條件改接正式授權美股半導體 ETF「SMH」(Twelve Data)，以相對 60 日均線乖離率判定（≥0% 止跌回穩、<-5% 轉弱），
  不再依賴已斷源的費城半導體指數 (INTL_SOX_INDEX)；若 SMH 尚未更新為即時或資料過舊（落後台股逾 4 個營業日），
  誠實標示為無資料且不誤判。
- 每條都標示數值、日期與來源：'live' (官方／授權資料自動更新) 或 'seed' (手寫數值，不會自動更新，且可能早已過期)。
  只有 live 的條件算作「已驗證」；seed 的條件照算但分開統計並標示，不混進已驗證的比例。
- 不產生任何情境機率或「目前最像哪個情境」的結論 — 條件之間彼此重疊，加總成比例沒有統計意義。
"""
from common import safe_float as _num
from data_health import STALE_BUSINESS_DAYS, business_days_between, parse_date
from live_pulse import live_daily_flows, to_iso_date

RETIRED_METRICS = {"INTL_DXY", "INTL_SOX_INDEX"}

# (id, 情境, 角色, 說明, 指標代碼, 運算, 門檻, 出處)  運算：'lt' 小於、'gt' 大於、'ge' 大於等於、'between' 區間 [lo, hi]
SCENARIO_CONDITIONS = [
    ("bull_us10y", "BULL", "trigger", "美國 10 年期公債殖利率回落至 4.5% 以下", "US_10Y_YIELD", "lt", 4.5, "樂觀情境 成立條件 1"),
    ("bull_usd_broad", "BULL", "trigger", "FRED 廣義美元指數 (DTWEXBGS) 低於 122", "INTL_USD_BROAD", "lt", 122.0, "樂觀情境 核心觀察指標"),
    ("bull_twd", "BULL", "trigger", "新台幣升破 32.3 (兌美元匯率低於 32.3)", "TW_USD_TWD", "lt", 32.3, "樂觀情境 核心觀察指標"),
    ("bull_smh", "BULL", "trigger", "美股半導體 ETF (SMH，Twelve Data 授權) 站穩 60 日均線之上 (相對 60MA ≥ 0%)", "_US_SMH_VS_MA60", "ge", 0.0, "樂觀情境 成立條件 2"),
    ("bull_foreign", "BULL", "trigger", "外資現貨由賣轉買 (近 5 個交易日外資累計淨買超)", "_FOREIGN_5D", "gt", 0.0, "樂觀情境 成立條件 2"),
    ("bull_inv", "BULL", "invalidation", "失效：美債 10 年期殖利率突破 5.25%", "US_10Y_YIELD", "gt", 5.25, "樂觀情境 失效條件"),
    ("base_us10y", "BASE", "trigger", "美債 10 年期殖利率於 4.8%~5.1% 震盪", "US_10Y_YIELD", "between", (4.8, 5.1), "中性情境 成立條件 1"),
    ("base_usd_broad", "BASE", "trigger", "FRED 廣義美元指數 (DTWEXBGS) 維持 122~126 區間", "INTL_USD_BROAD", "between", (122.0, 126.0), "中性情境 成立條件 1"),
    ("base_twd", "BASE", "trigger", "新台幣於 32.6~33.0 區間", "TW_USD_TWD", "between", (32.6, 33.0), "中性情境 成立條件 1"),
    ("base_taiex", "BASE", "trigger", "加權指數於 36,000~42,000 點箱型", "TW_TAIEX_INDEX", "between", (36000.0, 42000.0), "中性情境 成立條件 2"),
    ("base_ndc", "BASE", "trigger", "景氣燈號維持紅燈 (綜合判斷分數 38 分以上)", "TW_NDC_SCORE", "ge", 38.0, "中性情境 成立條件 3"),
    ("base_inv", "BASE", "invalidation", "失效：加權指數跌破 35,500 點", "TW_TAIEX_INDEX", "lt", 35500.0, "中性情境 失效條件"),
    ("bear_us10y", "BEAR", "trigger", "美債 10 年期殖利率飆破 5.3%", "US_10Y_YIELD", "gt", 5.3, "悲觀情境 成立條件 1"),
    ("bear_usd_broad", "BEAR", "trigger", "FRED 廣義美元指數 (DTWEXBGS) 衝破 126", "INTL_USD_BROAD", "gt", 126.0, "悲觀情境 成立條件 1"),
    ("bear_twd", "BEAR", "trigger", "新台幣貶破 33.2", "TW_USD_TWD", "gt", 33.2, "悲觀情境 成立條件 1"),
    ("bear_smh", "BEAR", "trigger", "美股半導體 ETF (SMH，Twelve Data 授權) 跌破 60 日均線逾 5% (相對 60MA < -5%)", "_US_SMH_VS_MA60", "lt", -5.0, "悲觀情境 成立條件 2"),
    ("bear_sell", "BEAR", "trigger", "外資單日賣超超過 800 億並連續出現 (近 5 個交易日內連續 2 天以上)", "_FOREIGN_SELL_STREAK", "ge", 2.0, "悲觀情境 核心觀察指標"),
    ("bear_inv", "BEAR", "invalidation", "失效：外銷訂單年增率仍在 40% 以上 (悲觀情境僅止於估值修正)", "TW_EXPORT_ORDERS", "yoy_ge", 40.0, "悲觀情境 失效條件"),
]
FOREIGN_SELL_THRESHOLD_BILLION = -800.0


def _judge(op, threshold, value):
    if value is None:
        return None
    if op == "lt":
        return value < threshold
    if op == "gt":
        return value > threshold
    if op in ("ge", "yoy_ge"):
        return value >= threshold
    if op == "between":
        return threshold[0] <= value <= threshold[1]
    return None


def _rule_text(op, th):
    if op == "between":
        return f"{th[0]:g} ~ {th[1]:g}"
    return {"lt": f"< {th:g}", "gt": f"> {th:g}", "ge": f"≥ {th:g}", "yoy_ge": f"年增率 ≥ {th:g}%"}[op]


def _is_live(m):
    if m.get("metric_code") in RETIRED_METRICS:
        return False
    return str(m.get("revision_version") or "").startswith("live") or m.get("metric_code") == "TW_TAIEX_INDEX"


def _foreign_series(flows):
    return [(r["date"], r["foreign"]) for r in flows if r.get("foreign") is not None]


def _derive_smh_signal(dash, ref_date):
    """
    由 etf_center 的美股半導體 ETF (SMH，Twelve Data 正式授權來源) 計算相對 60 日均線乖離率 (%)。
    若 SMH 尚未更新為即時來源、缺少 60MA 指標或交易日落後台股參考日超過 STALE_BUSINESS_DAYS 個營業日，
    一律回傳 value=None（不誤判為成立／未成立），並在 as_of 中誠實標註原因。
    """
    etfs = (dash.get("etf_center") or {}).get("etfs") or []
    smh = next((e for e in etfs if isinstance(e, dict) and e.get("etf_code") == "SMH"), None)
    if not smh:
        return None
    live_blk = smh.get("live") if isinstance(smh.get("live"), dict) else {}
    smh_date = to_iso_date(live_blk.get("last_date") or smh.get("trade_date"))
    is_live = smh.get("metrics_source") == "live" or smh.get("score_source") == "live"
    if not is_live:
        return (None, f"{smh_date or 'N/A'}（SMH 尚未更新授權即時行情，不誤判）", None, "%")
    if ref_date and smh_date:
        lag = business_days_between(parse_date(smh_date), parse_date(ref_date))
        if lag > STALE_BUSINESS_DAYS:
            return (None, f"{smh_date}（SMH 落後台股 {lag} 個營業日，資料過舊不誤判）", None, "%")
    vs_ma60 = _num(live_blk.get("vs_ma60_pct"))
    if vs_ma60 is None:
        vs_ma60 = _num(smh.get("vs_ma60_pct"))
    if vs_ma60 is None:
        close = _num(live_blk.get("last_close") if live_blk.get("last_close") is not None else smh.get("close_price"))
        ma60 = _num(live_blk.get("ma60"))
        if close is not None and ma60 and ma60 > 0:
            vs_ma60 = round((close / ma60 - 1.0) * 100.0, 2)
    if vs_ma60 is None:
        return (None, f"{smh_date or 'N/A'}（SMH 60 日均線資料不足，不誤判）", None, "%")
    return (round(float(vs_ma60), 2), smh_date, "live", "%")


def compute_scenario_monitor(dash):
    macro = {m["metric_code"]: m for m in (dash.get("macro_latest") or [])}
    flows = live_daily_flows(dash.get("institutional_flows"))
    fs = _foreign_series(flows)
    last5 = fs[-5:]
    derived = {}
    if len(last5) >= 3:
        derived["_FOREIGN_5D"] = (round(sum(v for _d, v in last5), 1), last5[-1][0], "live", "億元")
        streak = best = 0
        for _d, v in last5:
            streak = streak + 1 if v < FOREIGN_SELL_THRESHOLD_BILLION else 0
            best = max(best, streak)
        derived["_FOREIGN_SELL_STREAK"] = (float(best), last5[-1][0], "live", "天")

    ref_dates = [d for d in (
        flows[-1]["date"] if flows else None,
        to_iso_date((macro.get("TW_TAIEX_INDEX") or {}).get("period_covered")),
    ) if d]
    ref_date = max(ref_dates) if ref_dates else None
    smh_sig = _derive_smh_signal(dash, ref_date)
    if smh_sig is not None:
        derived["_US_SMH_VS_MA60"] = smh_sig

    conds = []
    for cid, scen, role, label, code, op, th, source in SCENARIO_CONDITIONS:
        value = as_of = src = unit = None
        if code in derived:
            value, as_of, src, unit = derived[code]
        elif code in macro:
            m = macro[code]
            value = m.get("yoy_pct") if op == "yoy_ge" else m.get("cleaned_value")
            as_of = m.get("period_covered")
            src = "live" if _is_live(m) else "seed"
            unit = m.get("unit")
        met = _judge(op, th, value)
        conds.append({"id": cid, "scenario": scen, "role": role, "label": label, "rule": _rule_text(op, th), "metric_code": code,
                      "value": value, "as_of": as_of, "source": src, "unit": unit, "met": met, "origin": source})
    summary = {}
    for scen in ("BULL", "BASE", "BEAR"):
        trig = [c for c in conds if c["scenario"] == scen and c["role"] == "trigger"]
        inv = [c for c in conds if c["scenario"] == scen and c["role"] == "invalidation"]
        summary[scen] = {
            "triggers_total": len(trig),
            "live_met": sum(1 for c in trig if c["met"] is True and c["source"] == "live"),
            "live_known": sum(1 for c in trig if c["met"] is not None and c["source"] == "live"),
            "seed_met": sum(1 for c in trig if c["met"] is True and c["source"] == "seed"),
            "seed_known": sum(1 for c in trig if c["met"] is not None and c["source"] == "seed"),
            "no_data": sum(1 for c in trig if c["met"] is None),
            "invalidation_hit": [c["id"] for c in inv if c["met"] is True],
        }
    return {"conditions": conds, "summary": summary, "flows_through": flows[-1]["date"] if flows else None,
            "note": "美元條件採 FRED 廣義美元指數 (DTWEXBGS) 校準門檻，半導體條件採授權美股 ETF (SMH) 相對 60 日均線；若 SMH 尚未更新或過舊則標示無資料不誤判。只回答「條件現在成不成立」，不產生機率。"}
