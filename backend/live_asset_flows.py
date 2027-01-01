"""
台灣整體資產配置與資金流向矩陣 — 即時資料自動組裝模組 (Live Asset Allocation Flows)

職責：
由資料庫中已抓取之官方總經統計（央行／國發會／財政部／經濟部／MOPS／FRED）、
三大法人逐日與月累計籌碼（TWSE／TAIFEX）及台美 ETF 即時行情，自動更新
`asset_allocation_flows` 的 6 條主脈絡（FLOW_01 ~ FLOW_06），取代早期靜態種子字串。

原則：
- 嚴守防重複計算口徑說明（Stock vs Primary Flow vs Secondary Execution）。
- 任一指標暫時缺值時自動略過該段描述，不拋出例外也不寫入誤導性舊數字。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import safe_float  # noqa: E402


def _latest_macros(conn):
    """回傳 {metric_code: row_dict}，同一指標優先取 period_covered 最新且為 live 的列。"""
    rows = conn.execute(
        """SELECT metric_code, period_covered, release_date, cleaned_value, prev_value, mom_pct, yoy_pct, revision_version
           FROM macro_observations
           ORDER BY period_covered DESC, CASE WHEN revision_version LIKE 'live%' THEN 0 ELSE 1 END"""
    ).fetchall()
    out = {}
    for r in rows:
        code = r["metric_code"]
        if code not in out:
            out[code] = dict(r)
    return out


def _val(macros, code, field="cleaned_value"):
    return safe_float((macros.get(code) or {}).get(field))


def _per(macros, code):
    return str((macros.get(code) or {}).get("period_covered") or "")


def _rel(macros, code):
    return str((macros.get(code) or {}).get("release_date") or _per(macros, code) or "")


def _flow_dir(val, inflow_thr=0.0, outflow_thr=0.0):
    if val is None:
        return "STRUCTURAL_SHIFT"
    if val > inflow_thr:
        return "CONFIRMED_INFLOW"
    if val < outflow_thr:
        return "CONFIRMED_OUTFLOW"
    return "STRUCTURAL_SHIFT"


def apply_live_asset_flows(conn=None):
    """依最新官方總經、法人籌碼與 ETF 資料動態覆寫 `asset_allocation_flows` (FLOW_01 ~ FLOW_06)。"""
    from db import get_connection

    own = conn is None
    conn = conn or get_connection()
    try:
        cur = conn.cursor()
        macros = _latest_macros(conn)

        daily_flows = [
            dict(r)
            for r in cur.execute(
                """SELECT * FROM institutional_flows
                   WHERE period_type = 'DAILY'
                   ORDER BY period_label DESC LIMIT 5"""
            ).fetchall()
        ]
        monthly_row = cur.execute(
            """SELECT * FROM institutional_flows
               WHERE period_type = 'MONTHLY'
               ORDER BY period_label DESC LIMIT 1"""
        ).fetchone()
        monthly_flow = dict(monthly_row) if monthly_row else {}
        latest_daily = daily_flows[0] if daily_flows else {}
        latest_date = str(latest_daily.get("period_label") or "")[:10] or _per(macros, "TW_TAIEX_INDEX")

        foreign_5d = sum(safe_float(r.get("foreign_net_billion"), 0.0) or 0.0 for r in daily_flows)
        itc_5d = sum(safe_float(r.get("itc_net_billion"), 0.0) or 0.0 for r in daily_flows)
        foreign_m = safe_float(monthly_flow.get("foreign_net_billion"))
        itc_m = safe_float(monthly_flow.get("itc_net_billion"))
        futures_oi = None
        margin_bal = None
        for r in daily_flows:
            if futures_oi is None and r.get("foreign_futures_oi_contracts") is not None:
                futures_oi = int(r["foreign_futures_oi_contracts"])
            if margin_bal is None and r.get("margin_balance_billion") is not None:
                margin_bal = safe_float(r["margin_balance_billion"])

        tw_etf_aum_row = cur.execute(
            """SELECT SUM(m.aum_value) AS tot_aum, COUNT(*) AS cnt
               FROM etf_master m JOIN etf_daily_metrics d ON m.etf_code = d.etf_code
               WHERE m.listing_market = 'TW' AND m.aum_value IS NOT NULL"""
        ).fetchone()
        tw_etf_aum_b = safe_float(tw_etf_aum_row["tot_aum"]) if tw_etf_aum_row else None
        tw_etf_aum_trillion = round(tw_etf_aum_b / 10000.0, 4) if tw_etf_aum_b else None

        bond_rows = [
            dict(r)
            for r in cur.execute(
                """SELECT m.etf_code, m.etf_name, m.listing_market, d.dividend_yield_pct, d.return_1y_total_pct, m.aum_value
                   FROM etf_master m JOIN etf_daily_metrics d ON m.etf_code = d.etf_code
                   WHERE m.asset_class = '債券' AND m.etf_code IN ('00679B','00937B','LQD','TLT','SGOV')
                   ORDER BY m.listing_market, m.etf_code"""
            ).fetchall()
        ]
        tw_bond_aum_b = sum(
            safe_float(r.get("aum_value"), 0.0) or 0.0
            for r in bond_rows
            if r.get("listing_market") == "TW" and r.get("aum_value")
        )
        bond_yields = [safe_float(r.get("dividend_yield_pct")) for r in bond_rows if safe_float(r.get("dividend_yield_pct"))]
        avg_bond_y = round(sum(bond_yields) / len(bond_yields), 2) if bond_yields else None
        bond_r1m = []
        for r in bond_rows:
            hist = [
                h[0]
                for h in cur.execute(
                    "SELECT close_price FROM etf_price_history WHERE etf_code = ? ORDER BY trade_date",
                    (r["etf_code"],),
                )
                if h[0] and float(h[0]) > 0
            ]
            if len(hist) >= 21:
                bond_r1m.append((hist[-1] / hist[-21] - 1.0) * 100.0)
        avg_bond_r1m = round(sum(bond_r1m) / len(bond_r1m), 2) if bond_r1m else None

        # 讀取各總經指標最新值
        dom_dep = _val(macros, "TW_DOM_BANK_DEPOSITS")
        fx_dep = _val(macros, "TW_FX_DEPOSIT_BAL")
        m1b = _val(macros, "TW_M1B_YOY")
        m2 = _val(macros, "TW_M2_YOY")
        spread = _val(macros, "TW_M1B_M2_SPREAD")
        giro = _val(macros, "TW_SEC_GIRO_BAL")
        fx_res = _val(macros, "TW_FX_RESERVES")
        us10y = _val(macros, "US_10Y_YIELD")
        fed_u = _val(macros, "US_FED_RATE_UPPER")
        usd_broad = _val(macros, "INTL_USD_BROAD")
        usdtwd = _val(macros, "TW_USD_TWD")
        mort = _val(macros, "TW_FIVE_BANK_MORTGAGE")
        mort_prev = _val(macros, "TW_FIVE_BANK_MORTGAGE", "prev_value")
        mort_diff = round(mort - mort_prev, 2) if (mort is not None and mort_prev is not None) else None
        new_rate = _val(macros, "TW_FIVE_BANK_NEW_RATE")
        loan_yoy = _val(macros, "TW_BANK_LOAN_INV_YOY")
        dom_loan = _val(macros, "TW_DOM_BANK_LOANS")
        exp_ord = _val(macros, "TW_EXPORT_ORDERS")
        exp_ord_yoy = _val(macros, "TW_EXPORT_ORDERS", "yoy_pct")
        customs = _val(macros, "TW_CUSTOMS_EXPORTS")
        customs_yoy = _val(macros, "TW_CUSTOMS_EXPORTS", "yoy_pct")
        mops_rev = _val(macros, "TW_MOPS_TOTAL_REV")
        mops_yoy = _val(macros, "TW_MOPS_TOTAL_REV", "yoy_pct")
        ndc = _val(macros, "TW_NDC_SCORE")

        f1_per = _per(macros, "TW_M2_YOY") or _per(macros, "TW_FX_DEPOSIT_BAL") or _per(macros, "TW_DOM_BANK_DEPOSITS") or latest_date
        f1_scope_parts = []
        if dom_dep is not None:
            f1_scope_parts.append(f"國銀總存款 {dom_dep:.2f} 兆元 ({_per(macros, 'TW_DOM_BANK_DEPOSITS')})")
        if fx_dep is not None:
            f1_scope_parts.append(f"外匯存款 {fx_dep / 10000.0:.2f} 兆元 ({_per(macros, 'TW_FX_DEPOSIT_BAL')})" if fx_dep > 1000 else f"外匯存款 {fx_dep:.2f} 兆元")
        f1_note_parts = []
        if m1b is not None and m2 is not None:
            f1_note_parts.append(f"M1B 年增 {m1b:+.2f}% / M2 年增 {m2:+.2f}%")
        if spread is not None:
            f1_note_parts.append(f"剪刀差 {spread:+.2f}%")

        f2_net = round(itc_5d, 2) if daily_flows else itc_m
        f2_scope_parts = []
        if giro is not None:
            f2_scope_parts.append(f"證券劃撥存款 {giro:.2f} 兆元 ({_per(macros, 'TW_SEC_GIRO_BAL')})")
        if tw_etf_aum_b is not None:
            f2_scope_parts.append(f"追蹤台股 ETF 總規模 {tw_etf_aum_b:,.0f} 億元")
        if itc_m is not None:
            f2_scope_parts.append(f"最新月投信累計 {itc_m:+.1f} 億元")
        f2_note = f"近 5 日投信累計 {itc_5d:+.1f} 億元" + (f"｜融資餘額 {margin_bal:,.1f} 億元" if margin_bal is not None else "")

        f3_net = round(foreign_m, 2) if foreign_m is not None else round(foreign_5d, 2)
        f3_scope_parts = []
        if fx_res is not None:
            f3_scope_parts.append(f"外匯存底 {fx_res:,.2f} 億美元 ({_per(macros, 'TW_FX_RESERVES')})")
        if foreign_m is not None:
            f3_scope_parts.append(f"最新月外資現貨累計 {foreign_m:+.1f} 億元")
        if futures_oi is not None:
            f3_scope_parts.append(f"台指期未平倉 {futures_oi:+,d} 口")
        f3_note_parts = []
        if usd_broad is not None:
            f3_note_parts.append(f"FRED廣義美元(DTWEXBGS) {usd_broad:.2f}")
        if us10y is not None:
            f3_note_parts.append(f"美債10Y {us10y:.2f}%")
        if usdtwd is not None:
            f3_note_parts.append(f"新台幣 {usdtwd:.3f}")

        f4_scope_parts = []
        if us10y is not None:
            f4_scope_parts.append(f"美債 10Y 殖利率 {us10y:.2f}%")
        if fed_u is not None:
            f4_scope_parts.append(f"聯邦資金上限 {fed_u:.2f}%")
        if tw_bond_aum_b > 0:
            f4_scope_parts.append(f"追蹤台股債券 ETF 規模 {tw_bond_aum_b:,.0f} 億元")
        f4_note = (
            f"核心債券 ETF 平均配息率 {avg_bond_y:.2f}%" if avg_bond_y is not None else "追蹤台美長天期公債與投等債 ETF"
        ) + (f"｜近 1 月平均報酬 {avg_bond_r1m:+.2f}%" if avg_bond_r1m is not None else "")

        f5_scope = (
            f"五大銀行新承做房貸 {mort:,.2f} 億元 ({_per(macros, 'TW_FIVE_BANK_MORTGAGE')})"
            if mort is not None
            else "五大銀行新承做購屋貸款 (央行月統計)"
        )
        f5_note = (
            f"五大銀行新承做放款利率 {new_rate:.3f}% ({_per(macros, 'TW_FIVE_BANK_NEW_RATE')})"
            if new_rate is not None
            else "房貸撥款屬落後交屋指標，須與建物買賣移轉棟數分開解讀。"
        )

        f6_scope_parts = []
        if loan_yoy is not None:
            f6_scope_parts.append(f"放款與投資年增 {loan_yoy:+.2f}%")
        if exp_ord is not None:
            f6_scope_parts.append(f"外銷訂單 {exp_ord:,.1f} 億美元" + (f" ({exp_ord_yoy:+.1f}%)" if exp_ord_yoy is not None else ""))
        if customs is not None:
            f6_scope_parts.append(f"海關出口 {customs:,.1f} 億美元" + (f" ({customs_yoy:+.1f}%)" if customs_yoy is not None else ""))
        f6_note_parts = []
        if mops_rev is not None:
            f6_note_parts.append(f"上市櫃月營收 {mops_rev:,.2f} 兆元" + (f" ({mops_yoy:+.1f}%)" if mops_yoy is not None else ""))
        if ndc is not None:
            f6_note_parts.append(f"景氣燈號 {ndc:.0f} 分")
        if new_rate is not None:
            f6_note_parts.append(f"新放款利率 {new_rate:.3f}%")

        valid_sources = {r[0] for r in cur.execute("SELECT source_id FROM data_sources")}

        def _src(preferred):
            if preferred in valid_sources:
                return preferred
            return next(iter(valid_sources), "SRC_CBC")

        asset_flows = [
            (
                "FLOW_01", f1_per, _rel(macros, "TW_M2_YOY") or latest_date,
                "銀行體系存款池", "銀行存款 (活存/定存/外匯存款)", "國銀總存款與貨幣供給 (M1B/M2)",
                round(dom_dep, 4) if dom_dep is not None else 0.0, "兆元(TWD)",
                round(spread, 2) if spread is not None else 0.0,
                _flow_dir(m2, 5.0, 0.0), "DIRECT_STAT", "A",
                "｜".join(f1_scope_parts) or "中央銀行貨幣總計數與存款統計",
                "【防重複計算】企業出口外匯收入存入銀行計入外匯存款(M2)，尚未結匯或轉入股市前，不得同時計入股市資金池；定儲解約轉活存屬存款內部結構位移。",
                _src("SRC_CBC"), "｜".join(f1_note_parts) or "由央行即時開放資料自動更新。",
            ),
            (
                "FLOW_02", latest_date, latest_date,
                "內資散戶與機構資金池", "股票市場 (台股交割池與被動ETF)", "證券劃撥存款＋追蹤台股ETF＋投信買賣超",
                round(giro, 4) if giro is not None else (tw_etf_aum_trillion or 0.0),
                "兆元(劃撥餘額)" if giro is not None else "兆元(追蹤ETF規模)",
                f2_net if f2_net is not None else 0.0,
                _flow_dir(f2_net, 0.0, 0.0), "DIRECT_STAT", "A",
                "｜".join(f2_scope_parts) or "台股內資交割池與 ETF 資金動能",
                "【防重複計算】證券劃撥存款屬待命資金池(Stock)，ETF 淨申購屬初級市場配置流，投信買超屬次級市場執行，三者嚴禁直接相加。",
                _src("SRC_SITCA_TDCC"), f2_note,
            ),
            (
                "FLOW_03", latest_date, latest_date,
                "外資國際資金池 (FINI)", "股票市場與外匯市場", "外匯存底＋外資現貨買賣超／期貨淨未平倉",
                round(fx_res, 2) if fx_res is not None else 0.0, "億美元(外匯存底)",
                f3_net,
                _flow_dir(f3_net, 0.0, 0.0), "DIRECT_STAT", "A",
                "｜".join(f3_scope_parts) or "外資現貨與期貨籌碼動向",
                "【防重複計算】外資「台股現貨買賣超」與金管會「外資淨匯出入」不可相加；資金停泊保管專戶未匯出前僅屬股債部位調整。",
                _src("SRC_TWSE"), "｜".join(f3_note_parts) or "由證交所、期交所與總經即時資料自動更新。",
            ),
            (
                "FLOW_04", _per(macros, "US_10Y_YIELD") or latest_date, _rel(macros, "US_10Y_YIELD") or latest_date,
                "內資法人與避險資金池", "債券市場 (固定收益ETF)", "台美長天期美債與投資等級債ETF",
                round(tw_bond_aum_b / 10000.0, 4) if tw_bond_aum_b > 0 else round(us10y or 0.0, 2),
                "兆元(追蹤債券ETF規模)" if tw_bond_aum_b > 0 else "%(美債10Y殖利率)",
                avg_bond_r1m if avg_bond_r1m is not None else 0.0,
                _flow_dir(avg_bond_r1m, 0.2, -0.2), "PROXY_INDICATOR", "B",
                "｜".join(f4_scope_parts) or "固定收益債券 ETF 殖利率與規模",
                "【防重複計算】境內募集之海外債券 ETF 最終匯出購買海外債券，於國際收支金融帳計入證券投資流出，不得與境內債券發行重複計算。",
                _src("SRC_SITCA_TDCC"), f4_note,
            ),
            (
                "FLOW_05", _per(macros, "TW_FIVE_BANK_MORTGAGE") or latest_date, _rel(macros, "TW_FIVE_BANK_MORTGAGE") or latest_date,
                "銀行信貸與民間購屋資金", "房地產市場", "五大銀行新承做購屋貸款與放款利率",
                round(mort, 2) if mort is not None else 0.0, "億元(五大銀行新房貸)",
                mort_diff if mort_diff is not None else 0.0,
                "STRUCTURAL_SHIFT", "DIRECT_STAT", "A",
                f5_scope,
                "【防重複計算】新增房貸撥款為過去預售屋交屋或成屋過戶之落後資金交割，並非當月新增買氣；須與建物買賣移轉棟數分開解讀。",
                _src("SRC_CBC"), f5_note,
            ),
            (
                "FLOW_06", _per(macros, "TW_EXPORT_ORDERS") or _per(macros, "TW_BANK_LOAN_INV_YOY") or latest_date,
                _rel(macros, "TW_EXPORT_ORDERS") or latest_date,
                "銀行企業信貸與企業自有資金", "企業資本支出與實質投資", "外銷訂單＋海關出口＋全體月營收＋銀行放款",
                round(dom_loan, 4) if dom_loan is not None else (round(exp_ord, 2) if exp_ord is not None else 0.0),
                "兆元(國銀放款總額)" if dom_loan is not None else "億美元(外銷訂單)",
                round(exp_ord_yoy, 2) if exp_ord_yoy is not None else (round(loan_yoy, 2) if loan_yoy is not None else 0.0),
                _flow_dir(exp_ord_yoy if exp_ord_yoy is not None else loan_yoy, 0.0, 0.0), "DIRECT_STAT", "A",
                "｜".join(f6_scope_parts) or "企業實質投資與外銷訂單動能",
                "【防重複計算】企業向銀行借款(負債端)與設備採購支出(資產端)為資金籌措與運用的兩端，不得重複加總。",
                _src("SRC_CBC"), "｜".join(f6_note_parts) or "由央行、經濟部、財政部與 MOPS 即時資料自動更新。",
            ),
        ]

        cur.executemany(
            """INSERT OR REPLACE INTO asset_allocation_flows
               (flow_id, period_covered, release_date, source_pool, asset_class, sub_category,
                total_scale_value, scale_unit, net_flow_value, flow_direction, observation_type,
                quality_grade, statistical_scope, double_counting_guard, source_id, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            asset_flows,
        )
        conn.commit()
        return {"applied": True, "rows": len(asset_flows), "as_of": latest_date}
    finally:
        if own:
            conn.close()
