"""
長天期台股模擬投資組合經理 — 確定性量化紀律引擎 (Zero-Key Rule-Based Portfolio Manager)

設計原因：
GitHub Models (`models.github.ai`) 已於 2026-07-30 正式停用，因此雲端排程預設改由本模組
執行 **100% 免費、免 API Key、可完全重現** 的長天期量化投資紀律決策，並為每一筆 BUY / SELL
產生具體數據支撐的交易理由與完整盤後簡報（若未來使用者自行設定外部 LLM 金鑰與端點，
仍可由 `paper_portfolio_ai.py` 優先呼叫外部 AI，失敗時自動無縫退回本引擎）。

四大核心規則（嚴守排除 00406A / 00400A / 00631L / 主動型 / Covered Call / 槓反 ETF）：
1. 高股息除息現金再投入（Rule 1）：待再投入高股息 >= NT$10,000 時，優先買進市值型 ETF（0050/006208/0052）。
2. 單一持股集中度控管減碼（Rule 2）：權重 > 36% 且獲利 >= 12% 或短中期模型 B <= 35（或權重 > 42%），部分減碼至 ~30%。
3. 長天期分批建倉 / 回檔加碼（Rule 3）：無減碼、現金 >= 20% 且距上次交易達冷卻期時，
   依「市值型 40% / 核心半導體 20% / 高股息 20%」目標權重補強最大缺口（拒絕追高日漲 > 2.5%）。
4. 預設續抱觀望（Rule 4）：未觸發上述任一明確訊號時執行 HOLD，絕不為了交易而交易。
"""
from datetime import date
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import safe_float  # noqa: E402
from data_health import business_days_between, parse_date  # noqa: E402
from paper_portfolio import (  # noqa: E402
    DEFAULT_FEE_CONFIG,
    HIGH_DIVIDEND_TICKERS,
    MARKET_CAP_TICKERS,
    SEMI_CORE_TICKERS,
    apply_regime_tilt,
    calc_trade_costs,
    classify_v2_category,
    compute_risk_and_guardrails,
    compute_tsmc_lookthrough_detail,
    is_excluded_ticker,
    resolve_v2_config,
    truncate_reason,
)
from paper_portfolio_backtest import (  # noqa: E402
    BAND_PROFILES,
    V2_HIGH_DIV_TICKERS,
    V2_MARKET_CAP_TICKERS,
    V2_SEMI_CORE_TICKERS,
    compute_dynamic_target_weights,
    compute_regime_signal_from_series,
)

MAX_PRE_BUY_WEIGHT_PCT = 32.0


def _single_ticker_budget_cap(ticker, holdings, nav, pending_added_twd=0.0, max_weight_pct=MAX_PRE_BUY_WEIGHT_PCT):
    """回傳單一標的在買進後不超過 max_weight_pct（預設 32%）的前提下仍可買進的最大金額。"""
    cur_val = (safe_float((holdings.get(ticker) or {}).get("market_value_twd"), 0.0) or 0.0) + float(pending_added_twd or 0.0)
    return max(0.0, float(nav or 0.0) * (float(max_weight_pct) / 100.0) - cur_val)


def _extract_market_ctx(brief):
    taiex = (brief.get("market_index") or {}).get("發行量加權股價指數") or {}
    flow0 = (brief.get("institutional_flows_5d") or [{}])[0] if brief.get("institutional_flows_5d") else {}
    macro = _extract_macro(brief.get("macro_highlights"))
    smh = macro.get("US_ETF_SMH") or {}
    smh_is_live = smh.get("metrics_source") == "live" and smh.get("is_fresh") is not False
    return {
        "taiex_close": safe_float(taiex.get("close_index")),
        "taiex_chg": safe_float(taiex.get("change_pct")),
        "foreign_bil": safe_float(flow0.get("foreign_billion")),
        "total_3insti_bil": safe_float(flow0.get("total_billion")),
        "us10y": safe_float((macro.get("US_10Y_YIELD") or {}).get("value")),
        "fed_upper": safe_float((macro.get("US_FED_RATE_UPPER") or {}).get("value")),
        "usd_broad": safe_float((macro.get("INTL_USD_BROAD") or {}).get("value")),
        "vix": safe_float((macro.get("INTL_VIX") or {}).get("value")),
        "smh_val": safe_float(smh.get("value")) if smh_is_live else None,
        "smh_chg": safe_float(smh.get("change_pct")) if smh_is_live else None,
        "smh_period": smh.get("period"),
        "smh_stale": bool(smh) and not smh_is_live,
    }


def refresh_rule_briefing(new_state, brief, decision, news_headlines=None):
    """於成交結算後重產盤後簡報，確保總資產、現金比重、Alpha、穿透 2330 與風控提示與帳本 100% 一致。"""
    post_portfolio = {
        "cash_twd": new_state.get("cash_twd", 0.0),
        "pending_high_div_cash_twd": new_state.get("pending_high_div_cash_twd", 0.0),
        "holdings": list((new_state.get("holdings") or {}).values()),
        "totals": new_state.get("totals") or {},
        "benchmark_0050": new_state.get("benchmark_0050") or {},
    }
    post_rm = compute_risk_and_guardrails(
        new_state, {"portfolio_nav": [], "benchmark_0050_nav": []}
    )
    post_alerts = post_rm["rebalance_alerts"]
    v2_cfg = resolve_v2_config(new_state)
    v2_diag = dict(decision.get("v2_diagnostics") or brief.get("v2_diagnostics") or {})
    if v2_cfg.get("mode") == "v2_flexible_full":
        v2_diag["v2_config"] = v2_cfg
        v2_diag["tsmc_lookthrough"] = compute_tsmc_lookthrough_detail(new_state)
    return _build_briefing_markdown(
        as_of=new_state.get("last_decision_date") or brief["as_of_date"],
        portfolio=post_portfolio,
        orders=decision.get("orders") or [],
        top_action=new_state.get("last_action") or decision.get("action") or "HOLD",
        top_reason=new_state.get("last_reason") or decision.get("reason") or "",
        market_ctx=_extract_market_ctx(brief),
        news_headlines=news_headlines,
        alerts=post_alerts,
        v2_diag=v2_diag if v2_cfg.get("mode") == "v2_flexible_full" else None,
    )

CATEGORY_TARGETS = (
    ("market_cap", "市值型核心", MARKET_CAP_TICKERS, 40.0),
    ("semi_core", "半導體核心", SEMI_CORE_TICKERS, 20.0),
    ("high_div", "高股息現金流", HIGH_DIVIDEND_TICKERS, 20.0),
)

V2_CATEGORY_LABELS = {
    "market_cap": "市值型核心",
    "semi_core": "半導體核心",
    "high_div": "高股息防禦",
}


def _calc_odd_lot_shares(ticker, budget, avail_cash, price, fee_cfg=None):
    """計算在 budget 與 avail_cash 內可買進的最大整數零股數（>= 1 股，支援盤中零股滿倉）。"""
    px = safe_float(price, 0.0)
    cap = min(float(budget or 0.0), float(avail_cash or 0.0))
    if not px or px <= 0 or cap < px + 1.0:
        return 0
    cfg = fee_cfg or DEFAULT_FEE_CONFIG
    est = int(cap // px)
    while est > 0:
        gross = round(est * px, 2)
        fee, _ = calc_trade_costs("BUY", ticker, gross, cfg)
        if gross + fee <= cap + 1e-6:
            return est
        est -= 1
    return 0


def _days_between(d1, d2):
    """計算兩個 YYYY-MM-DD 日期之間的天數差；無法解析時回傳 999。"""
    if not d1 or not d2:
        return 999
    try:
        dt1 = date.fromisoformat(str(d1)[:10])
        dt2 = date.fromisoformat(str(d2)[:10])
        return max(0, (dt2 - dt1).days)
    except (TypeError, ValueError):
        return 999


def _calc_affordable_shares(ticker, budget, avail_cash, price, fee_cfg=None):
    """依預算與可用現金計算最大可買進整數股數（低價股取百股、高價股取十股）。"""
    px = safe_float(price, 0.0)
    cap = min(float(budget or 0.0), float(avail_cash or 0.0))
    if not px or px <= 0 or cap <= 0:
        return 0
    cfg = fee_cfg or DEFAULT_FEE_CONFIG

    # 預留約 0.15% 手續費空間後再做精確驗證，確保絕不超出現金
    est_max = int(cap / (px * 1.0015))
    while est_max > 0:
        gross = round(est_max * px, 2)
        fee, _ = calc_trade_costs("BUY", ticker, gross, cfg)
        if gross + fee <= cap + 1e-6:
            break
        est_max -= 1
    if est_max < 1:
        return 0

    if px < 500.0 and est_max >= 100:
        est_max = (est_max // 100) * 100
    elif px >= 500.0 and est_max >= 10:
        est_max = (est_max // 10) * 10

    while est_max > 0:
        gross = round(est_max * px, 2)
        fee, _ = calc_trade_costs("BUY", ticker, gross, cfg)
        if gross + fee <= cap + 1e-6:
            return est_max
        est_max -= 1
    return 0


def _extract_macro(macro_highlights):
    out = {}
    for m in macro_highlights or []:
        code = m.get("metric_code")
        if code:
            out[code] = m
    return out


def _fmt_price(px):
    val = safe_float(px)
    if val is None:
        return "N/A"
    return f"{val:,.0f}" if val >= 500 else f"{val:.2f}"


def _build_asset_metric_note(asset):
    parts = []
    if asset.get("asset_type") == "STOCK":
        pe = safe_float(asset.get("pe_ratio"))
        rev_yoy = safe_float(asset.get("rev_yoy_pct"))
        if pe is not None:
            parts.append(f"PE {pe:.1f}")
        if rev_yoy is not None:
            parts.append(f"營收YoY {rev_yoy:+.1f}%")
    else:
        sa = safe_float(asset.get("score_a"))
        sb = safe_float(asset.get("score_b"))
        dy = safe_float(asset.get("dividend_yield_pct"))
        if sa is not None or sb is not None:
            parts.append(f"A:{sa:.0f}/B:{sb:.0f}" if sa is not None and sb is not None else (f"A:{sa:.0f}" if sa is not None else f"B:{sb:.0f}"))
        if dy is not None and dy > 0:
            parts.append(f"殖利率{dy:.1f}%")
    return " ".join(parts)


def _is_buy_eligible(ticker, asset):
    if not asset:
        return False
    px = safe_float(asset.get("close_price"))
    if px is None or px <= 0:
        return False
    blocked, _ = is_excluded_ticker(ticker, name=asset.get("name", ""))
    return not blocked


def _build_briefing_markdown(
    as_of, portfolio, orders, top_action, top_reason, market_ctx, news_headlines, alerts, v2_diag=None
):
    tot = portfolio.get("totals") or {}
    bench = portfolio.get("benchmark_0050") or {}
    nav = safe_float(tot.get("total_nav_twd"), 0.0) or 0.0
    cash = safe_float(portfolio.get("cash_twd"), 0.0) or 0.0
    cash_pct = (cash / nav * 100.0) if nav > 0 else 100.0
    cum_ret = safe_float(tot.get("cum_return_pct"), 0.0) or 0.0
    b_nav = safe_float(bench.get("nav_twd"), 0.0) or 0.0
    b_ret = safe_float(bench.get("return_pct"), 0.0) or 0.0
    alpha = safe_float(tot.get("alpha_vs_0050_pct"), 0.0) or 0.0
    pending_div = safe_float(portfolio.get("pending_high_div_cash_twd"), 0.0) or 0.0

    lines = [
        f"### 【台股長天期模擬投組盤後簡報｜{as_of}｜量化紀律投組經理】",
        f"- **目前總資產與累積報酬率**：NT$ {nav:,.0f}（累積報酬 `{cum_ret:+.2f}%`｜可用現金 NT$ {cash:,.0f}，現金比重 {cash_pct:.1f}%）",
        f"- **與同期買進持有 0050 對照**：0050 含息基準 NT$ {b_nav:,.0f}（`{b_ret:+.2f}%`）｜投組超額報酬 `{alpha:+.2f}%`",
        f"- **今日操作（{top_action}）與逐筆買賣理由**：",
    ]
    if orders:
        for od in orders:
            act_lbl = "買進" if od["action"] == "BUY" else "賣出"
            est_amt = float(od["shares"]) * float(od.get("price") or 0.0)
            lines.append(
                f"  - {act_lbl} `{od['ticker']} {od.get('name', '')}` **{int(od['shares']):,} 股** @ {_fmt_price(od.get('price'))}"
                f"（約 NT$ {est_amt:,.0f}）"
            )
            lines.append(f"    - **{act_lbl}理由**：{od['reason']}")
    else:
        lines.append(f"  - **HOLD 續抱觀望**：{top_reason}")

    macro_parts = []
    if market_ctx.get("taiex_close") is not None:
        chg_str = f"（{market_ctx['taiex_chg']:+.2f}%）" if market_ctx.get("taiex_chg") is not None else ""
        macro_parts.append(f"加權指數 {market_ctx['taiex_close']:,.2f}{chg_str}")
    if market_ctx.get("foreign_bil") is not None:
        macro_parts.append(f"外資 {market_ctx['foreign_bil']:+.1f} 億")
    if market_ctx.get("total_3insti_bil") is not None:
        macro_parts.append(f"三大法人 {market_ctx['total_3insti_bil']:+.1f} 億")
    if market_ctx.get("smh_val") is not None:
        smh_chg = f"（{market_ctx['smh_chg']:+.2f}%）" if market_ctx.get("smh_chg") is not None else ""
        macro_parts.append(f"美股半導體 SMH ${market_ctx['smh_val']:.2f}{smh_chg}")
    elif market_ctx.get("smh_stale"):
        per_txt = f"截至 {market_ctx['smh_period']}" if market_ctx.get("smh_period") else "尚未更新"
        macro_parts.append(f"美股半導體 SMH（資料過舊／{per_txt}，不作為即時依據）")
    if market_ctx.get("usd_broad") is not None:
        macro_parts.append(f"FRED廣義美元(DTWEXBGS) {market_ctx['usd_broad']:.2f}")
    if market_ctx.get("us10y") is not None:
        macro_parts.append(f"美債10Y {market_ctx['us10y']:.2f}%")
    if market_ctx.get("fed_upper") is not None:
        macro_parts.append(f"Fed上限 {market_ctx['fed_upper']:.2f}%")
    if market_ctx.get("vix") is not None:
        macro_parts.append(f"VIX {market_ctx['vix']:.2f}")
    lines.append(f"- **大盤、籌碼與總經環境摘要**：{'｜'.join(macro_parts) if macro_parts else '官方數據正常更新中'}")

    if v2_diag:
        reg = v2_diag.get("regime") or {}
        tw = reg.get("target_weights") or {}
        tsmc = v2_diag.get("tsmc_lookthrough") or {}
        shadow = v2_diag.get("bfi82u_shadow") or {}
        v2_cfg = v2_diag.get("v2_config") or {}
        tgt_txt = (
            f"市值 {tw.get('market_cap', 47.5):.1f}% / 半導體 {tw.get('semi_core', 22.5):.1f}% / 高股息 {tw.get('high_div', 30.0):.1f}%"
            if tw else "均衡中樞"
        )
        f5_txt = f"{shadow['foreign_5d_bil']:+.1f}億" if shadow.get("foreign_5d_bil") is not None else "無資料"
        lines.append(
            f"- **v2 彈性滿倉 Regime 與穿透診斷**：Regime `{reg.get('label', '中性均衡')}`（分數 {reg.get('effective_regime_score', 0.0):+.2f}，目標 {tgt_txt}）"
            f"｜穿透式 2330 曝險 **{tsmc.get('tsmc_lookthrough_pct', 0.0):.1f}%**（{tsmc.get('warning_label', '正常')}）"
            f"｜BFI82U 外資5日 {f5_txt}（Shadow 觀察，未參與權重偏移）"
        )

    top_news = [str(n.get("title") or "").strip() for n in (news_headlines or []) if n.get("title")][:3]
    if top_news:
        lines.append("- **今日關注財經頭條**：")
        for t in top_news:
            lines.append(f"  - {t}")

    lines.append("- **後續觀察重點與風險提示**：")
    if alerts:
        for a in alerts[:3]:
            lines.append(f"  - {a.get('message')}")
    elif v2_diag:
        lines.append("  - v2 彈性滿倉護欄正常：三大類權重與穿透式 2330 曝險皆處安全區間。")
    else:
        lines.append("  - 目前單一持股均低於 35% 警戒上限，風控狀態良好。")
    if v2_diag:
        div_thr = int((v2_diag.get("v2_config") or {}).get("dividend_reinvest_threshold_twd", 3000))
        lines.append(f"  - 股息／現金零股再投入門檻：NT$ {div_thr:,}（目前可用現金 NT$ {cash:,.0f}，達門檻即免冷卻期補滿欠配分類）。")
    else:
        lines.append(f"  - 待再投入高股息現金：NT$ {pending_div:,.0f}（達 NT$ 10,000 將自動優先再投入市值型 ETF）。")
    lines.append("  - 嚴守排除清單：不買進 `00406A`、`00400A`、`00631L` 與任何主動型／Covered Call／槓反 ETF。")
    return "\n".join(lines)


def _resolve_v2_regime_inputs(brief, market_ctx):
    """從 brief 提取 v2 Regime 所需序列；單元測試未帶 regime_inputs 時自動退回 macro_highlights 與法人快照。"""
    ri = dict(brief.get("regime_inputs") or {})
    if ri.get("vix") is None and market_ctx.get("vix") is not None:
        ri["vix"] = market_ctx["vix"]
    if not ri.get("dgs10_series") and market_ctx.get("us10y") is not None:
        ri["dgs10_series"] = [market_ctx["us10y"]]
    if not ri.get("foreign_flows_5d") and brief.get("institutional_flows_5d"):
        ri["foreign_flows_5d"] = brief["institutional_flows_5d"]
    return ri


def _resolve_trading_days_since_rebalance(brief, as_of):
    """計算距離上次主動換倉（SELL/REBALANCE）之交易日數。"""
    explicit = brief.get("trading_days_since_rebalance")
    if explicit is not None and not isinstance(explicit, bool):
        try:
            return max(0, int(explicit))
        except (TypeError, ValueError):
            pass
    ref_date = brief.get("last_rebalance_date") or brief.get("last_trade_date")
    if not ref_date:
        return 999
    taiex_dates = (brief.get("regime_inputs") or {}).get("taiex_dates") or []
    if taiex_dates:
        cnt = sum(1 for d in taiex_dates if str(ref_date)[:10] < str(d)[:10] <= str(as_of)[:10])
        if cnt > 0 or str(as_of)[:10] <= str(ref_date)[:10]:
            return cnt
    d1, d2 = parse_date(str(ref_date)[:10]), parse_date(str(as_of)[:10])
    if d1 and d2:
        return max(0, business_days_between(d1, d2))
    return _days_between(ref_date, as_of)


def _select_v2_buy_plan_for_category(cat, budget, cat_target_twd, holdings, assets_by_code, v2_cfg, added_by_ticker):
    """
    依 v2 分類規則將某分類買進預算拆分為 [(ticker, asset, alloc_budget)]：
    - market_cap: 優先 0050，次選 006208
    - semi_core: 遵守 keep_legacy_2330，新增買進優先導向 0052（次選 00891）
    - high_div: 依 high_div_mix（預設 00713 70% / 0056 30%）依標的次缺口分配
    """
    if budget <= 0:
        return []
    if cat == "market_cap":
        for code in V2_MARKET_CAP_TICKERS:
            a = assets_by_code.get(code)
            if _is_buy_eligible(code, a):
                return [(code, a, budget)]
        return []
    if cat == "semi_core":
        order = list(V2_SEMI_CORE_TICKERS) + (["00891"] if v2_cfg.get("keep_legacy_2330", True) else ["00891", "2330"])
        for code in order:
            a = assets_by_code.get(code)
            if _is_buy_eligible(code, a):
                return [(code, a, budget)]
        return []
    if cat == "high_div":
        raw_mix = v2_cfg.get("high_div_mix") or {"00713": 0.70, "0056": 0.30}
        eligible_mix = []
        for code, w in raw_mix.items():
            a = assets_by_code.get(code)
            if w > 0 and _is_buy_eligible(code, a):
                eligible_mix.append((code, float(w), a))
        if not eligible_mix:
            for code in V2_HIGH_DIV_TICKERS:
                a = assets_by_code.get(code)
                if _is_buy_eligible(code, a):
                    eligible_mix.append((code, 1.0, a))
                    break
        if not eligible_mix:
            return []
        w_sum = sum(w for _c, w, _a in eligible_mix)
        scored = []
        for code, w, a in eligible_mix:
            nw = w / w_sum
            cur_mv = (safe_float((holdings.get(code) or {}).get("market_value_twd"), 0.0) or 0.0) + float(added_by_ticker.get(code, 0.0))
            sub_gap = cat_target_twd * nw - cur_mv
            scored.append((sub_gap, nw, code, a))
        pos = [item for item in scored if item[0] > 1.0]
        if not pos:
            # 所有成分皆已達或高於 sub_target 時，按原 mix 比例分配（或小額歸最大 mix）
            if budget < 10_000.0 or len(scored) == 1:
                scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                return [(scored[0][2], scored[0][3], budget)]
            return [(c, a, budget * nw) for _g, nw, c, a in sorted(scored, key=lambda x: x[1], reverse=True)]
        if budget < 10_000.0 or len(pos) == 1:
            pos.sort(key=lambda x: (x[0], x[1]), reverse=True)
            return [(pos[0][2], pos[0][3], budget)]
        gap_sum = sum(item[0] for item in pos)
        pos.sort(key=lambda x: x[0], reverse=True)
        return [(c, a, budget * (g / gap_sum)) for g, _nw, c, a in pos]
    return []


def _evaluate_v2_flexible_full_decision(brief, v2_cfg, news_headlines=None):
    """
    執行 v2 彈性滿倉輪動決策引擎（複用 paper_portfolio_backtest 之 Regime、彈性區間與穿透表）：
    1. 保留既有 2330 並無稅費以可用現金／股息（>= dividend_reinvest_threshold_twd）免冷卻零股補滿欠配分類；
    2. 滿倉後達冷卻期 + 偏離 >= min_drift_pct + 換股金額 >= min_trade_amount_twd → 同日一賣一買零現金換股；
    3. 防禦期輪動至高息低波（不退回現金）；BFI82U 外資訊號採 shadow mode（active_in_weights=False）。
    """
    as_of = brief["as_of_date"]
    portfolio = brief.get("portfolio") or {}
    fee_cfg = (portfolio.get("fee_config") or DEFAULT_FEE_CONFIG) if isinstance(portfolio.get("fee_config"), dict) else DEFAULT_FEE_CONFIG
    tot = portfolio.get("totals") or {}
    cash = safe_float(portfolio.get("cash_twd"), 0.0) or 0.0
    holdings_list = portfolio.get("holdings") or []
    holdings = {h["ticker"]: h for h in holdings_list if h.get("ticker")}
    assets_by_code = {a["ticker"]: a for a in (brief.get("tracked_assets") or []) if a.get("ticker")}
    mv_total = sum(safe_float(h.get("market_value_twd"), 0.0) or 0.0 for h in holdings_list)
    nav = safe_float(tot.get("total_nav_twd"), 0.0) or (cash + mv_total)
    market_ctx = _extract_market_ctx(brief)

    # 1. 複用單一來源計算 Regime 與動態目標權重（BFI82U 嚴格採 shadow mode，不參與權重偏移）
    bands = BAND_PROFILES[v2_cfg["band_profile"]]
    ri = _resolve_v2_regime_inputs(brief, market_ctx)
    etf_c = ri.get("etf_closes") or {}
    sig = compute_regime_signal_from_series(
        taiex_closes=ri.get("taiex_closes"),
        vix_val=ri.get("vix"),
        dgs10_vals=ri.get("dgs10_series"),
        mcap_closes=etf_c.get("0050"),
        semi_closes=etf_c.get("0052"),
        hdiv_closes=etf_c.get("00713"),
        foreign_flows_5d=ri.get("foreign_flows_5d"),
        include_foreign_flow=False,
    )
    eff_r, eff_s, regime_label = apply_regime_tilt(
        sig["regime_score"], sig["semi_tilt"], v2_cfg["regime_tilt"]
    )
    cat_targets = compute_dynamic_target_weights(eff_r, eff_s, bands)

    # 2. 計算三大互斥分類現行市值與偏離
    cat_mv = {"market_cap": 0.0, "semi_core": 0.0, "high_div": 0.0}
    for code, h in holdings.items():
        mv = safe_float(h.get("market_value_twd"), 0.0) or 0.0
        if mv <= 0 and safe_float(h.get("weight_pct"), 0.0):
            mv = nav * (safe_float(h.get("weight_pct"), 0.0) / 100.0)
        cat = classify_v2_category(code)
        if cat:
            cat_mv[cat] += mv

    cat_cur_w = {c: (cat_mv[c] / nav * 100.0 if nav > 0 else 0.0) for c in ("market_cap", "semi_core", "high_div")}
    cat_target_twd = {c: nav * (cat_targets[c] / 100.0) for c in ("market_cap", "semi_core", "high_div")}
    cat_drift_pct = {c: cat_targets[c] - cat_cur_w[c] for c in ("market_cap", "semi_core", "high_div")}
    max_drift = max(abs(v) for v in cat_drift_pct.values()) if cat_drift_pct else 0.0

    sell_need_twd = sum(max(0.0, cat_mv[c] - cat_target_twd[c]) for c in cat_mv)
    buy_need_twd = sum(max(0.0, cat_target_twd[c] - cat_mv[c]) for c in cat_mv)
    planned_swap_twd = min(sell_need_twd, buy_need_twd)

    td_since_rebal = _resolve_trading_days_since_rebalance(brief, as_of)
    cooldown_days = int(v2_cfg["cooldown_trading_days"])
    min_trade_twd = float(v2_cfg["min_trade_amount_twd"])
    min_drift_pct = float(v2_cfg["min_drift_pct"])
    div_threshold_twd = float(v2_cfg["dividend_reinvest_threshold_twd"])
    keep_2330 = bool(v2_cfg.get("keep_legacy_2330", True))

    orders = []
    sim_cash = cash
    added_by_ticker = {}
    added_by_cat = {"market_cap": 0.0, "semi_core": 0.0, "high_div": 0.0}

    def _deploy_cash_to_underweight(avail_cash_limit, reason_prefix, allow_sweep=True):
        nonlocal sim_cash
        deploy_budget = min(sim_cash, avail_cash_limit)
        if deploy_budget < 1.0:
            return
        gaps = []
        for cat in ("market_cap", "semi_core", "high_div"):
            g_twd = max(0.0, cat_target_twd[cat] - (cat_mv[cat] + added_by_cat[cat]))
            if g_twd > 1.0:
                gaps.append((g_twd, cat))
        if not gaps:
            # 現金雖達門檻但無正缺口（極端四捨五入），挑目標權重最大分類
            top_c = max(cat_targets, key=lambda k: cat_targets[k])
            gaps = [(deploy_budget, top_c)]
        gaps.sort(reverse=True)

        # 小額現金／股息直接投入最大缺口單一分類，避免拆分過碎
        if deploy_budget < 20_000.0 or len(gaps) == 1:
            alloc_cats = [(gaps[0][1], deploy_budget)]
        else:
            total_g = sum(g for g, _c in gaps)
            alloc_cats = [(c, deploy_budget * (g / total_g)) for g, c in gaps]

        buy_by_ticker = {}
        for cat, cat_budget in alloc_cats:
            if cat_budget < 100.0:
                continue
            plan = _select_v2_buy_plan_for_category(
                cat, cat_budget, cat_target_twd[cat], holdings, assets_by_code, v2_cfg, added_by_ticker
            )
            for code, asset, alloc_b in plan:
                px = safe_float(asset.get("close_price"), 0.0)
                shares = _calc_odd_lot_shares(code, alloc_b, sim_cash, px, fee_cfg)
                if shares >= 1:
                    gross = round(shares * px, 2)
                    fee, _ = calc_trade_costs("BUY", code, gross, fee_cfg)
                    sim_cash = round(max(0.0, sim_cash - gross - fee), 2)
                    added_by_ticker[code] = added_by_ticker.get(code, 0.0) + gross
                    added_by_cat[cat] += gross
                    if code in buy_by_ticker:
                        buy_by_ticker[code]["shares"] += shares
                    else:
                        buy_by_ticker[code] = {
                            "action": "BUY",
                            "ticker": code,
                            "name": asset.get("name", code),
                            "shares": shares,
                            "price": round(px, 4),
                            "cat": cat,
                        }

        # 尾數清掃：若有剩餘現金仍可買進 >= 1 股最欠配分類標的，掃滿至 ~100%
        if allow_sweep and sim_cash >= 50.0:
            for _ in range(3):
                rem_gaps = sorted(
                    [(cat_target_twd[c] - (cat_mv[c] + added_by_cat[c]), c) for c in ("market_cap", "semi_core", "high_div")],
                    reverse=True,
                )
                swept = False
                for _rg, cat in rem_gaps:
                    plan = _select_v2_buy_plan_for_category(
                        cat, sim_cash, cat_target_twd[cat], holdings, assets_by_code, v2_cfg, added_by_ticker
                    )
                    if not plan:
                        continue
                    code, asset, _ab = plan[0]
                    px = safe_float(asset.get("close_price"), 0.0)
                    shares = _calc_odd_lot_shares(code, sim_cash, sim_cash, px, fee_cfg)
                    if shares >= 1:
                        gross = round(shares * px, 2)
                        fee, _ = calc_trade_costs("BUY", code, gross, fee_cfg)
                        sim_cash = round(max(0.0, sim_cash - gross - fee), 2)
                        added_by_ticker[code] = added_by_ticker.get(code, 0.0) + gross
                        added_by_cat[cat] += gross
                        if code in buy_by_ticker:
                            buy_by_ticker[code]["shares"] += shares
                        else:
                            buy_by_ticker[code] = {
                                "action": "BUY",
                                "ticker": code,
                                "name": asset.get("name", code),
                                "shares": shares,
                                "price": round(px, 4),
                                "cat": cat,
                            }
                        swept = True
                        break
                if not swept:
                    break

        for code, od in buy_by_ticker.items():
            cat = od.pop("cat")
            cat_lbl = V2_CATEGORY_LABELS.get(cat, cat)
            od["reason"] = truncate_reason(
                f"{reason_prefix}補強{cat_lbl}(目標{cat_targets[cat]:.1f}%/現{cat_cur_w[cat]:.1f}%｜{regime_label})，零股買{code}@{_fmt_price(od['price'])}。"
            )
            orders.append(od)

    # ------------------------------------------------------------------
    # 分支 1：無稅費現金過渡／首日建倉（空手或可用現金 >= min_trade_amount_twd）
    # 先用既有現金補滿欠配分類至 100% 滿倉，絕不賣出既有 2330 白付 0.3% 個股證交稅
    # ------------------------------------------------------------------
    if (not holdings or cash >= min_trade_twd) and cash >= div_threshold_twd:
        prefix = "v2首日滿倉建倉，" if not holdings else f"v2無稅費滿倉過渡(保留2330、現金NT${cash:,.0f})，"
        _deploy_cash_to_underweight(sim_cash, prefix, allow_sweep=True)

    # ------------------------------------------------------------------
    # 分支 2：同日一賣一買零現金換股（REBALANCE）
    # 需同時滿足：冷卻期滿 + 偏離 >= min_drift_pct + 換股金額 >= min_trade_amount_twd
    # ------------------------------------------------------------------
    elif (
        holdings
        and td_since_rebal >= cooldown_days
        and max_drift >= min_drift_pct
        and planned_swap_twd >= min_trade_twd
    ):
        min_leg = 5_000.0
        over_cats = [c for c in ("market_cap", "semi_core", "high_div") if (cat_mv[c] - cat_target_twd[c]) >= min_leg]
        under_cats = [c for c in ("market_cap", "semi_core", "high_div") if (cat_target_twd[c] - cat_mv[c]) >= min_leg]

        # 預先計算可賣清單（嚴守 keep_legacy_2330：優先調整 ETF，不輕易砍既有 2330）
        planned_sells = []
        total_sell_gross = 0.0
        semi_band_max_twd = nav * (float(bands["semi_core"][2]) / 100.0)
        for cat in over_cats:
            rem_sell = cat_mv[cat] - cat_target_twd[cat]
            cat_codes = [code for code in holdings if classify_v2_category(code) == cat]
            # ETF 優先賣出，個股 2330 排最後；同類依超配程度高到低
            def _sell_sort_key(c):
                is_legacy_stock = 1 if (c == "2330" and keep_2330) else 0
                mv_c = safe_float((holdings.get(c) or {}).get("market_value_twd"), 0.0) or 0.0
                if cat == "high_div":
                    mix = v2_cfg.get("high_div_mix") or {"00713": 0.70, "0056": 0.30}
                    t_mv = cat_target_twd[cat] * float(mix.get(c, 0.0))
                    return (is_legacy_stock, -(mv_c - t_mv))
                return (is_legacy_stock, -mv_c)

            cat_codes.sort(key=_sell_sort_key)
            for code in cat_codes:
                if rem_sell < min_leg:
                    break
                if code == "2330" and keep_2330:
                    # 除非 2330 單檔已突破 semi_core 區間上限，否則絕不為常態換股賣出 2330
                    mv_2330 = safe_float((holdings.get("2330") or {}).get("market_value_twd"), 0.0) or 0.0
                    if mv_2330 <= semi_band_max_twd:
                        continue
                    rem_sell = min(rem_sell, mv_2330 - semi_band_max_twd)
                h = holdings[code]
                held = int(h.get("shares") or 0)
                asset = assets_by_code.get(code) or {}
                px = safe_float(asset.get("close_price")) or safe_float(h.get("last_price"), 0.0)
                if held <= 0 or not px or px <= 0:
                    continue
                qty = min(held, int(rem_sell // px))
                if qty >= 1:
                    gross = round(qty * px, 2)
                    fee, tax = calc_trade_costs("SELL", code, gross, fee_cfg)
                    net_in = round(gross - fee - tax, 2)
                    cat_lbl = V2_CATEGORY_LABELS.get(cat, cat)
                    planned_sells.append({
                        "action": "SELL",
                        "ticker": code,
                        "name": h.get("name") or asset.get("name") or code,
                        "shares": qty,
                        "price": round(px, 4),
                        "gross": gross,
                        "net_in": net_in,
                        "reason": truncate_reason(
                            f"v2零現金換股賣超配{cat_lbl}(現{cat_cur_w[cat]:.1f}%->目標{cat_targets[cat]:.1f}%｜{regime_label})。"
                        ),
                    })
                    rem_sell -= gross
                    total_sell_gross += gross

        # 確認有足夠可買標的與換股規模後，才執行同日一賣一買
        has_buyable_under = any(
            _select_v2_buy_plan_for_category(c, 10_000.0, cat_target_twd[c], holdings, assets_by_code, v2_cfg, added_by_ticker)
            for c in under_cats
        )
        if planned_sells and has_buyable_under and total_sell_gross >= min_trade_twd * 0.85:
            for ps in planned_sells:
                sim_cash = round(sim_cash + ps["net_in"], 2)
                orders.append({
                    "action": "SELL",
                    "ticker": ps["ticker"],
                    "name": ps["name"],
                    "shares": ps["shares"],
                    "price": ps["price"],
                    "reason": ps["reason"],
                })
            # 同日立即將賣出所得＋既有現金全數買入欠配分類（防禦期自動輪動至高息低波，不退回現金）
            _deploy_cash_to_underweight(sim_cash, "v2同日零現金換股，", allow_sweep=True)
        elif cash >= div_threshold_twd:
            _deploy_cash_to_underweight(sim_cash, f"v2股息/現金達NT${div_threshold_twd:,.0f}，", allow_sweep=True)

    # ------------------------------------------------------------------
    # 分支 3：低門檻股息／現金零股投入（免等 30 日冷卻期）
    # ------------------------------------------------------------------
    elif cash >= div_threshold_twd:
        _deploy_cash_to_underweight(sim_cash, f"v2股息/現金達NT${div_threshold_twd:,.0f}免冷卻零股投入，", allow_sweep=True)

    # ------------------------------------------------------------------
    # 分支 4：HOLD 續抱觀望
    # ------------------------------------------------------------------
    if not orders:
        top_action = "HOLD"
        parts = []
        if market_ctx.get("taiex_close") is not None:
            chg_s = f"({market_ctx['taiex_chg']:+.2f}%)" if market_ctx.get("taiex_chg") is not None else ""
            parts.append(f"加權{market_ctx['taiex_close']:,.0f}{chg_s}")
        parts.append(f"v2 Regime {regime_label}({eff_r:+.2f})")
        if td_since_rebal < cooldown_days:
            why = f"距上次主動換倉{td_since_rebal}/{cooldown_days}交易日冷卻期內且最大偏離{max_drift:.1f}%，滿倉續抱"
        elif max_drift < min_drift_pct:
            why = f"最大分類偏離{max_drift:.1f}%未達{min_drift_pct:.1f}%換股門檻，滿倉續抱"
        else:
            why = f"預估換股金額NT${planned_swap_twd:,.0f}低於NT${min_trade_twd:,.0f}門檻，滿倉續抱"
        top_reason = truncate_reason("、".join(parts) + "；" + why + "。")
    else:
        acts = {o["action"] for o in orders}
        top_action = next(iter(acts)) if len(acts) == 1 else "REBALANCE"
        top_reason = truncate_reason("；".join(o["reason"] for o in orders)) if len(orders) == 1 else truncate_reason(
            f"v2執行{len(orders)}筆紀律調整：" + "、".join(f"{o['action']} {o['ticker']} {o['shares']}股" for o in orders)
        )

    pseudo_state = {
        "holdings": holdings,
        "cash_twd": cash,
        "totals": {"total_nav_twd": nav},
        "policy": {"v2_config": v2_cfg},
    }
    tsmc_detail = compute_tsmc_lookthrough_detail(pseudo_state)
    v2_diag = {
        "v2_config": v2_cfg,
        "regime": {
            "regime_tilt": v2_cfg["regime_tilt"],
            "auto_regime_score": sig["regime_score"],
            "effective_regime_score": eff_r,
            "semi_tilt": eff_s,
            "label": regime_label,
            "target_weights": {k: round(float(v), 2) for k, v in cat_targets.items()},
            "components": sig["components"],
            "signals_used": sig["signals_used"],
        },
        "tsmc_lookthrough": tsmc_detail,
        "bfi82u_shadow": sig["bfi82u_shadow"],
        "max_drift_pct": round(max_drift, 2),
        "trading_days_since_rebalance": td_since_rebal,
    }

    briefing_md = _build_briefing_markdown(
        as_of=as_of,
        portfolio=portfolio,
        orders=orders,
        top_action=top_action,
        top_reason=top_reason,
        market_ctx=market_ctx,
        news_headlines=news_headlines,
        alerts=brief.get("rebalance_alerts") or [],
        v2_diag=v2_diag,
    )
    return {
        "trade_date": as_of,
        "action": top_action,
        "orders": orders,
        "reason": top_reason,
        "briefing_md": briefing_md,
        "v2_diagnostics": v2_diag,
    }


def evaluate_rule_based_decision(brief, news_headlines=None):
    """
    依長天期量化紀律產生單日模擬決策 dict（完全免 API Key、確定性可重現）。
    支援 v2_flexible_full（預設）與 v1_legacy（向後相容）雙模式。
    回傳欄位：trade_date, action, orders (含每筆專屬 reason), reason, briefing_md。
    """
    v2_cfg = resolve_v2_config(brief.get("v2_config") or brief.get("policy"))
    if v2_cfg.get("mode") == "v2_flexible_full":
        return _evaluate_v2_flexible_full_decision(brief, v2_cfg, news_headlines=news_headlines)
    return _evaluate_v1_legacy_decision(brief, news_headlines=news_headlines)


def _evaluate_v1_legacy_decision(brief, news_headlines=None):
    """舊版 v1_legacy 量化紀律引擎（40/20/20 + 20% 現金底線），保留完整向後相容路徑。"""
    as_of = brief["as_of_date"]
    portfolio = brief.get("portfolio") or {}
    fee_cfg = (portfolio.get("fee_config") or DEFAULT_FEE_CONFIG) if isinstance(portfolio.get("fee_config"), dict) else DEFAULT_FEE_CONFIG
    tot = portfolio.get("totals") or {}
    nav = safe_float(tot.get("total_nav_twd"), 0.0) or 0.0
    cash = safe_float(portfolio.get("cash_twd"), 0.0) or 0.0
    cash_pct = (cash / nav * 100.0) if nav > 0 else 100.0
    pending_div = safe_float(portfolio.get("pending_high_div_cash_twd"), 0.0) or 0.0
    holdings_list = portfolio.get("holdings") or []
    holdings = {h["ticker"]: h for h in holdings_list if h.get("ticker")}
    assets_by_code = {a["ticker"]: a for a in (brief.get("tracked_assets") or []) if a.get("ticker")}

    days_since_trade = _days_between(brief.get("last_trade_date"), as_of)

    # 提取大盤、籌碼與總經訊號
    market_ctx = _extract_market_ctx(brief)
    taiex_close = market_ctx["taiex_close"]
    taiex_chg = market_ctx["taiex_chg"]
    foreign_bil = market_ctx["foreign_bil"]
    us10y = market_ctx["us10y"]
    vix = market_ctx["vix"]

    orders = []
    sim_cash = cash
    added_by_ticker = {}

    # ------------------------------------------------------------------
    # Rule 1：高股息除息現金累積 >= NT$10,000，優先再投入市值型 ETF
    # ------------------------------------------------------------------
    if pending_div >= 10_000.0 and sim_cash >= 10_000.0:
        cap_candidates = []
        for code in MARKET_CAP_TICKERS:
            a = assets_by_code.get(code)
            if not _is_buy_eligible(code, a):
                continue
            cap_room = _single_ticker_budget_cap(code, holdings, nav, added_by_ticker.get(code, 0.0), MAX_PRE_BUY_WEIGHT_PCT)
            if cap_room < 1_000.0:
                continue
            sa = safe_float(a.get("score_a"), 60.0)
            sb = safe_float(a.get("score_b"), 50.0)
            cap_candidates.append((sa * 0.6 + sb * 0.4, code, a, cap_room))
        if cap_candidates:
            cap_candidates.sort(key=lambda x: x[0], reverse=True)
            _, best_code, best_asset, cap_room = cap_candidates[0]
            px = safe_float(best_asset.get("close_price"), 0.0)
            shares = _calc_affordable_shares(best_code, min(pending_div, sim_cash, cap_room), sim_cash, px, fee_cfg)
            if shares > 0:
                gross = round(shares * px, 2)
                fee, _ = calc_trade_costs("BUY", best_code, gross, fee_cfg)
                sim_cash = max(0.0, sim_cash - gross - fee)
                added_by_ticker[best_code] = added_by_ticker.get(best_code, 0.0) + gross
                m_note = _build_asset_metric_note(best_asset)
                rsn = truncate_reason(
                    f"高股息待再投入達NT${pending_div:,.0f}，依紀律轉投入市值型{best_code}(@{_fmt_price(px)}，{m_note})複利滾存。"
                )
                orders.append({
                    "action": "BUY",
                    "ticker": best_code,
                    "name": best_asset.get("name", best_code),
                    "shares": shares,
                    "price": round(px, 4),
                    "reason": rsn,
                })

    # ------------------------------------------------------------------
    # Rule 2：單一持股權重超標減碼（集中度控管）
    # ------------------------------------------------------------------
    has_sell = False
    for h in holdings_list:
        code = h.get("ticker")
        if not code:
            continue
        w = safe_float(h.get("weight_pct"), 0.0) or 0.0
        pnl_pct = safe_float(h.get("unrealized_pnl_pct"), 0.0) or 0.0
        held = int(h.get("shares") or 0)
        if held <= 0 or nav <= 0:
            continue
        asset = assets_by_code.get(code) or {}
        sb = safe_float(asset.get("score_b"))
        px = safe_float(asset.get("close_price")) or safe_float(h.get("last_price"), 0.0)
        if not px or px <= 0:
            continue
        trigger_trim = (w > 36.0 and (pnl_pct >= 12.0 or (sb is not None and sb <= 35.0))) or (w > 42.0)
        if not trigger_trim:
            continue
        target_value = nav * 0.30
        excess_value = max(0.0, float(h.get("market_value_twd") or (held * px)) - target_value)
        raw_trim = int(excess_value // px)
        if code.startswith("00") and held >= 200 and raw_trim >= 100:
            trim_shares = (raw_trim // 100) * 100
        elif (not code.startswith("00")) and held >= 20 and raw_trim >= 10:
            trim_shares = (raw_trim // 10) * 10
        else:
            trim_shares = max(1, raw_trim)
        trim_shares = min(held, max(1, trim_shares))
        b_note = f"、模型B {sb:.0f}" if sb is not None else ""
        rsn = truncate_reason(
            f"{code}權重{w:.1f}%超35%上限(帳面{pnl_pct:+.1f}%{b_note})，執行紀律減碼至約30%控管集中風險。"
        )
        orders.append({
            "action": "SELL",
            "ticker": code,
            "name": h.get("name") or asset.get("name") or code,
            "shares": trim_shares,
            "price": round(px, 4),
            "reason": rsn,
        })
        has_sell = True

    # ------------------------------------------------------------------
    # Rule 3：長天期分批建倉 / 回檔加碼（無減碼、現金充足且冷卻期已滿）
    # ------------------------------------------------------------------
    if (not has_sell) and cash_pct >= 20.0 and ((not holdings) or days_since_trade >= 5):
        dip_taiex = taiex_chg is not None and taiex_chg <= -1.2
        dip_asset = any(
            _is_buy_eligible(code, a) and (safe_float(a.get("change_pct")) is not None and safe_float(a.get("change_pct")) <= -1.5)
            for code, a in assets_by_code.items()
        )
        dip_holding = any((safe_float(h.get("unrealized_pnl_pct")) or 0.0) <= -4.0 for h in holdings_list)
        value_etf = any(
            _is_buy_eligible(code, a)
            and a.get("asset_type") == "ETF"
            and (safe_float(a.get("score_b")) or 0.0) >= 60.0
            and (safe_float(a.get("score_a")) or 0.0) >= 55.0
            for code, a in assets_by_code.items()
        )
        trigger_dip = dip_taiex or dip_asset or dip_holding or value_etf
        trigger_ramp = (
            cash_pct >= 50.0
            and ((not holdings) or days_since_trade >= 7)
            and (vix is None or vix <= 35.0)
        )

        if trigger_dip or trigger_ramp:
            cat_gaps = []
            for cat_key, cat_label, codes, target_w in CATEGORY_TARGETS:
                cur_w = sum(safe_float((holdings.get(c) or {}).get("weight_pct"), 0.0) or 0.0 for c in codes)
                gap = target_w - cur_w
                if gap <= 0.5:
                    continue
                eligible = []
                for c in codes:
                    a = assets_by_code.get(c)
                    if not _is_buy_eligible(c, a):
                        continue
                    w = safe_float((holdings.get(c) or {}).get("weight_pct"), 0.0) or 0.0
                    chg = safe_float(a.get("change_pct"), 0.0) or 0.0
                    cap_room = _single_ticker_budget_cap(c, holdings, nav, added_by_ticker.get(c, 0.0), MAX_PRE_BUY_WEIGHT_PCT)
                    if w >= 30.0 or chg > 2.5 or cap_room < 10_000.0:
                        continue
                    if c == "2330":
                        pe = safe_float(a.get("pe_ratio"))
                        rev_yoy = safe_float(a.get("rev_yoy_pct"))
                        if (pe is not None and pe > 28.0) or (rev_yoy is not None and rev_yoy <= 0.0):
                            continue
                        score = 82.0 + (1.0 if chg < 0 else 0.0)
                    else:
                        sa = safe_float(a.get("score_a"), 60.0)
                        sb = safe_float(a.get("score_b"), 45.0)
                        dip_bonus = 6.0 if chg <= -1.0 else (2.0 if chg < 0 else 0.0)
                        score = sb * 0.55 + sa * 0.45 + dip_bonus
                    eligible.append((score, c, a, cap_room))
                if eligible:
                    eligible.sort(key=lambda x: x[0], reverse=True)
                    cat_gaps.append((gap, cat_label, eligible[0][1], eligible[0][2], eligible[0][3]))

            if cat_gaps:
                cat_gaps.sort(key=lambda x: x[0], reverse=True)
                gap_val, cat_label, pick_code, pick_asset, pick_cap_room = cat_gaps[0]
                budget = min(nav * 0.18, max(0.0, sim_cash - nav * 0.15), pick_cap_room)
                if budget >= 10_000.0:
                    px = safe_float(pick_asset.get("close_price"), 0.0)
                    shares = _calc_affordable_shares(pick_code, budget, sim_cash, px, fee_cfg)
                    if shares > 0:
                        gross = round(shares * px, 2)
                        fee, _ = calc_trade_costs("BUY", pick_code, gross, fee_cfg)
                        sim_cash = max(0.0, sim_cash - gross - fee)
                        added_by_ticker[pick_code] = added_by_ticker.get(pick_code, 0.0) + gross
                        if trigger_ramp and not trigger_dip:
                            trig_txt = f"現金偏高{cash_pct:.0f}%且距上次交易{days_since_trade}天" if holdings else f"空手現金{cash_pct:.0f}%建立首筆底倉"
                        else:
                            trig_txt = "逢回檔與估值訊號分批加碼"
                        flow_txt = f"外資{foreign_bil:+.0f}億、" if foreign_bil is not None else ""
                        m_note = _build_asset_metric_note(pick_asset)
                        rsn = truncate_reason(
                            f"{trig_txt}；{flow_txt}補強{cat_label}缺口({gap_val:.0f}%)，買{pick_code}@{_fmt_price(px)}({m_note})。"
                        )
                        orders.append({
                            "action": "BUY",
                            "ticker": pick_code,
                            "name": pick_asset.get("name", pick_code),
                            "shares": shares,
                            "price": round(px, 4),
                            "reason": rsn,
                        })

    # ------------------------------------------------------------------
    # Rule 4：預設 HOLD 續抱觀望
    # ------------------------------------------------------------------
    if not orders:
        top_action = "HOLD"
        parts = []
        if taiex_close is not None:
            chg_s = f"({taiex_chg:+.2f}%)" if taiex_chg is not None else ""
            parts.append(f"加權{taiex_close:,.0f}{chg_s}")
        if foreign_bil is not None:
            parts.append(f"外資{foreign_bil:+.1f}億")
        if us10y is not None:
            parts.append(f"美債10Y {us10y:.2f}%")
        if holdings and days_since_trade < 5:
            why = f"距前次交易僅{days_since_trade}天冷卻期內且無再平衡訊號，續抱觀望"
        elif cash_pct < 20.0:
            why = f"現金水位{cash_pct:.1f}%已達防禦下限，暫不追高續抱"
        else:
            why = f"現金{cash_pct:.1f}%、無急迫估值或集中度警示，依紀律續抱"
        top_reason = truncate_reason("、".join(parts) + ("；" if parts else "") + why + "。")
    else:
        acts = {o["action"] for o in orders}
        top_action = next(iter(acts)) if len(acts) == 1 else "REBALANCE"
        top_reason = truncate_reason("；".join(o["reason"] for o in orders)) if len(orders) == 1 else truncate_reason(
            f"執行{len(orders)}筆紀律調整：" + "、".join(f"{o['action']} {o['ticker']} {o['shares']}股" for o in orders)
        )

    briefing_md = _build_briefing_markdown(
        as_of=as_of,
        portfolio=portfolio,
        orders=orders,
        top_action=top_action,
        top_reason=top_reason,
        market_ctx=market_ctx,
        news_headlines=news_headlines,
        alerts=brief.get("rebalance_alerts") or [],
    )
    return {
        "trade_date": as_of,
        "action": top_action,
        "orders": orders,
        "reason": top_reason,
        "briefing_md": briefing_md,
    }
