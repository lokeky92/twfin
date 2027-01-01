"""
長天期台股模擬投資組合經理 — 確定性帳本與硬性風控引擎 (Paper Portfolio Ledger Engine)

設計原則：
1. 確定性算帳：現金、持股股數、移動加權均價、手續費、證交稅、除息自動入帳、0050 含息基準對照，
   全部由純 Python 算術處理，避免語言模型手算產生累積誤差。
2. 硬性政策護欄：
   - 黑名單攔截：明確排除 00406A、00400A、00631L，以及任何主動型 / Covered Call / 槓桿反向 ETF。
   - 帳務守門：買進不得超出現金、賣出不得超過既有股數、股數須為正整數、同日冪等防重複寫入。
   - 成本規則：手續費 0.1425% × 6 折（最低 1 元，支援盤中零股）；賣出證交稅 ETF 0.1% / 個股 0.3%。
   - 高股息現金流規則：高股息標的除息自動入帳並累計「待再投入高股息現金」，買進市值型 ETF 時優先沖銷。
3. 雙軌資料讀取：優先讀取 SQLite 最新官方資料；本機資料庫缺表或較舊時自動以 docs/data.json 補齊。
"""
import argparse
import copy
import csv
import json
import math
import os
import statistics
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import now_iso  # noqa: E402
from live_pulse import to_iso_date  # noqa: E402
from paper_portfolio_data import (  # noqa: E402
    BASE_DIR,
    CORE_UNIVERSE,
    DEFAULT_DATA_JSON_PATH,
    collect_market_snapshot,
    collect_taiex_series,
)

DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "portfolio_state.json")
DEFAULT_LOG_PATH = os.path.join(BASE_DIR, "trade_log.csv")


def get_default_paths():
    """回傳目前生效的 (state_path, log_path)，支援以環境變數覆寫供測試隔離使用。"""
    sp = os.environ.get("TWFIN_PORTFOLIO_STATE_PATH") or DEFAULT_STATE_PATH
    lp = os.environ.get("TWFIN_PORTFOLIO_LOG_PATH") or DEFAULT_LOG_PATH
    return sp, lp

INITIAL_CAPITAL_TWD = 1_000_000.0
BENCHMARK_TICKER = "0050"
MARKET_CAP_TICKERS = ("0050", "006208", "0052")
HIGH_DIVIDEND_TICKERS = ("0056", "00878", "00919", "00713")
EXCLUDED_TICKERS = {"00406A", "00400A", "00631L"}
EXCLUDED_NAME_KEYWORDS = ("主動", "掩護性買權", "covered call", "正2", "反1", "槓桿", "反向")

DEFAULT_FEE_CONFIG = {
    "commission_rate": 0.001425,
    "commission_discount": 0.6,
    "min_commission_twd": 1,
    "etf_tax_rate": 0.001,
    "stock_tax_rate": 0.003,
}

CSV_HEADERS = [
    "date",
    "action",
    "ticker",
    "name",
    "shares",
    "price",
    "gross_amount",
    "fee",
    "tax",
    "net_cash_flow",
    "cash_after",
    "total_nav",
    "cum_return_pct",
    "benchmark_0050_price",
    "benchmark_0050_nav",
    "benchmark_0050_return_pct",
    "alpha_pct",
    "decision_source",
    "reason",
]

MAX_REASON_CHARS = 100


class PortfolioError(Exception):
    """模擬投組引擎基礎例外。"""


class PolicyViolationError(PortfolioError):
    """違反投資紀律或排除清單。"""


class InsufficientCashError(PortfolioError):
    """可用現金不足。"""


class InsufficientSharesError(PortfolioError):
    """賣出股數超過庫存。"""


class AlreadyDecidedError(PortfolioError):
    """該交易日已有決策紀錄（冪等保護）。"""


class InvalidDecisionError(PortfolioError):
    """決策格式或價格不合法。"""


# ---------------------------------------------------------------------------
# 純函式：分類、風控、成本、除息與記帳
# ---------------------------------------------------------------------------
def is_excluded_ticker(ticker, name="", is_leveraged=False):
    """檢查標的是否觸犯排除原則（00406A、主動型、Covered Call、槓桿/反向）。回傳 (bool, reason)。"""
    code = str(ticker or "").strip().upper()
    if not code:
        return True, "標的代號不可為空"
    if code in EXCLUDED_TICKERS:
        return True, f"{code} 位於明確排除清單內（主動型／Covered Call／槓反 ETF）"
    if code.endswith("A"):
        return True, f"{code} 為台股主動型 ETF（具淨值侵蝕或 Covered Call 風險，依策略排除）"
    if is_leveraged or code.endswith("L") or code.endswith("R"):
        return True, f"{code} 為槓桿或反向型 ETF（具波動度耗損，依長天期策略排除）"
    nm_low = str(name or "").lower()
    for kw in EXCLUDED_NAME_KEYWORDS:
        if kw in nm_low:
            return True, f"{code} ({name}) 名稱含排除關鍵字「{kw}」"
    return False, ""


def classify_asset_type(ticker):
    """台股代號以 00 開頭視為 ETF，其餘視為一般股票。"""
    code = str(ticker or "").strip().upper()
    return "ETF" if code.startswith("00") else "STOCK"


def calc_trade_costs(action, ticker, gross_amount, fee_config=None):
    """計算手續費與證交稅。回傳 (fee_twd, tax_twd) 整數元組。"""
    cfg = {**DEFAULT_FEE_CONFIG, **(fee_config or {})}
    gross = float(gross_amount or 0.0)
    if gross <= 0:
        return 0, 0
    fee = max(
        int(cfg["min_commission_twd"]),
        int(round(gross * float(cfg["commission_rate"]) * float(cfg["commission_discount"]))),
    )
    act = str(action or "").upper()
    if act == "SELL":
        rate = float(cfg["etf_tax_rate"]) if classify_asset_type(ticker) == "ETF" else float(cfg["stock_tax_rate"])
        tax = int(gross * rate)
    else:
        tax = 0
    return fee, tax


def truncate_reason(reason, limit=MAX_REASON_CHARS):
    """清理換行與多餘空白並限制在 100 字以內。"""
    clean = " ".join(str(reason or "").split())
    if not clean:
        return "無明確估值或再平衡需求，依長天期紀律續抱觀望。"[:limit]
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


def create_initial_state(initial_capital=INITIAL_CAPITAL_TWD, now_str=None):
    """建立初始模擬帳戶狀態（預設 NT$ 1,000,000、100% 現金空手）。"""
    ts = now_str or now_iso()
    cap = float(initial_capital)
    return {
        "schema_version": 1,
        "account_name": "長天期台股模擬投資組合",
        "created_at": ts,
        "updated_at": ts,
        "initial_capital_twd": cap,
        "cash_twd": cap,
        "fee_config": dict(DEFAULT_FEE_CONFIG),
        "policy": {
            "horizon": "長天期（數季至數年），無明確估值變化或再平衡需求預設 HOLD",
            "core_universe": list(CORE_UNIVERSE),
            "market_cap_tickers": list(MARKET_CAP_TICKERS),
            "high_dividend_tickers": list(HIGH_DIVIDEND_TICKERS),
            "excluded_tickers": sorted(EXCLUDED_TICKERS),
            "dividend_rule": "高股息除息現金計入可用現金，並優先評估再投入市值型 ETF（0050/006208/0052）",
        },
        "holdings": {},
        "benchmark_0050": {
            "initialized": False,
            "start_date": None,
            "entry_price": 0.0,
            "shares": 0.0,
            "initial_fee_twd": 0,
            "dividends_reinvested_twd": 0.0,
            "processed_ex_dates": [],
            "last_price": 0.0,
            "nav_twd": cap,
            "return_pct": 0.0,
            "methodology": "初始日扣除單次買進手續費後全額買入 0050 並持有，除息當日按收盤價自動再投入（無未來資料）",
        },
        "dividends_received": [],
        "pending_high_div_cash_twd": 0.0,
        "totals": {
            "as_of_date": None,
            "market_value_twd": 0.0,
            "total_nav_twd": cap,
            "cum_return_pct": 0.0,
            "alpha_vs_0050_pct": 0.0,
            "total_fees_paid_twd": 0,
            "total_tax_paid_twd": 0,
            "total_dividends_twd": 0.0,
            "realized_pnl_twd": 0.0,
        },
        "last_decision_date": None,
        "last_action": None,
        "last_reason": None,
        "last_briefing_md": None,
    }


def _ensure_benchmark_initialized(state, prices_by_ticker, as_of_date):
    """若 0050 基準尚未鎖定起始日且當日有有效 0050 收盤價，以初始本金鎖定基準股數。"""
    bench = state["benchmark_0050"]
    p0050 = prices_by_ticker.get(BENCHMARK_TICKER)
    if not bench.get("initialized") and p0050 and p0050 > 0 and as_of_date:
        cap = float(state["initial_capital_twd"])
        fee, _ = calc_trade_costs("BUY", BENCHMARK_TICKER, cap, state.get("fee_config"))
        net_invest = max(0.0, cap - fee)
        shares = net_invest / float(p0050)
        bench.update({
            "initialized": True,
            "start_date": as_of_date,
            "entry_price": float(p0050),
            "shares": round(shares, 6),
            "initial_fee_twd": fee,
            "last_price": float(p0050),
            "nav_twd": round(shares * float(p0050), 2),
            "return_pct": round(((shares * float(p0050)) / cap - 1.0) * 100.0, 2),
        })


def apply_dividends(state, dividend_events, prices_by_ticker, as_of_date):
    """
    處理除息事件並自動計入可用現金（及 0050 基準除息再投入）。
    dividend_events: [(ticker, ex_date, cash_per_unit)]
    回傳實際入帳的新增事件清單。
    """
    s = copy.deepcopy(state)
    _ensure_benchmark_initialized(s, prices_by_ticker, as_of_date)

    seen_portfolio = {(d["ticker"], d["ex_date"]) for d in s.get("dividends_received", [])}
    applied = []

    for ticker, ex_date, cash_per_unit in sorted(dividend_events or [], key=lambda x: (x[1], x[0])):
        code = str(ticker or "").strip().upper()
        ex_iso = to_iso_date(ex_date) or str(ex_date or "")
        cpu = float(cash_per_unit or 0.0)
        if not code or not ex_iso or cpu <= 0 or (as_of_date and ex_iso > as_of_date):
            continue

        # 1) 模擬投組持有部位配息入帳
        holding = s["holdings"].get(code)
        if holding and holding.get("shares", 0) > 0 and (code, ex_iso) not in seen_portfolio:
            first_buy = holding.get("first_buy_date")
            # 必須在除息日之前已持有（若未紀錄建倉日則視為持有）
            if not first_buy or first_buy <= ex_iso:
                amt = round(int(holding["shares"]) * cpu, 2)
                s["cash_twd"] = round(float(s["cash_twd"]) + amt, 2)
                is_hd = code in HIGH_DIVIDEND_TICKERS
                if is_hd:
                    s["pending_high_div_cash_twd"] = round(float(s.get("pending_high_div_cash_twd", 0.0)) + amt, 2)
                rec = {
                    "ticker": code,
                    "ex_date": ex_iso,
                    "shares": int(holding["shares"]),
                    "cash_per_unit": cpu,
                    "amount_twd": amt,
                    "is_high_dividend": is_hd,
                }
                s["dividends_received"].append(rec)
                seen_portfolio.add((code, ex_iso))
                applied.append(rec)

        # 2) 0050 買進並持有基準：除息日（嚴格晚於基準起始日）以當日收盤價再投入
        bench = s["benchmark_0050"]
        if (
            code == BENCHMARK_TICKER
            and bench.get("initialized")
            and bench.get("start_date")
            and ex_iso > bench["start_date"]
            and ex_iso not in bench.get("processed_ex_dates", [])
        ):
            reinvest_price = prices_by_ticker.get(BENCHMARK_TICKER) or bench.get("last_price") or bench.get("entry_price")
            if reinvest_price and reinvest_price > 0:
                b_amt = float(bench["shares"]) * cpu
                fee, _ = calc_trade_costs("BUY", BENCHMARK_TICKER, b_amt, s.get("fee_config")) if b_amt > 10 else (0, 0)
                add_shares = max(0.0, b_amt - fee) / float(reinvest_price)
                bench["shares"] = round(float(bench["shares"]) + add_shares, 6)
                bench["dividends_reinvested_twd"] = round(float(bench.get("dividends_reinvested_twd", 0.0)) + b_amt, 2)
                bench.setdefault("processed_ex_dates", []).append(ex_iso)

    return s, applied


def mark_to_market(state, prices_by_ticker, as_of_date, names_by_ticker=None, now_str=None):
    """依最新收盤價更新持股估值、總資產淨值與 0050 基準淨值。"""
    s = copy.deepcopy(state)
    names = names_by_ticker or {}
    _ensure_benchmark_initialized(s, prices_by_ticker, as_of_date)

    mv_total = 0.0
    for code, h in s["holdings"].items():
        if code in names and names[code]:
            h["name"] = names[code]
        px = prices_by_ticker.get(code)
        if px is not None and px > 0:
            h["last_price"] = round(float(px), 4)
        else:
            px = h.get("last_price") or h.get("avg_cost") or 0.0
        shares = int(h["shares"])
        avg_cost = float(h["avg_cost"])
        mv = round(shares * float(px), 2)
        cost_basis = round(shares * avg_cost, 2)
        pnl = round(mv - cost_basis, 2)
        pnl_pct = round((pnl / cost_basis) * 100.0, 2) if cost_basis > 0 else 0.0
        h["market_value_twd"] = mv
        h["unrealized_pnl_twd"] = pnl
        h["unrealized_pnl_pct"] = pnl_pct
        mv_total += mv

    total_nav = round(float(s["cash_twd"]) + mv_total, 2)
    cap = float(s["initial_capital_twd"])
    cum_ret = round((total_nav / cap - 1.0) * 100.0, 2) if cap > 0 else 0.0

    # 更新持股權重
    for h in s["holdings"].values():
        h["weight_pct"] = round((h["market_value_twd"] / total_nav) * 100.0, 2) if total_nav > 0 else 0.0

    # 更新 0050 基準淨值
    bench = s["benchmark_0050"]
    p0050 = prices_by_ticker.get(BENCHMARK_TICKER)
    if bench.get("initialized"):
        px_b = float(p0050) if (p0050 and p0050 > 0) else float(bench.get("last_price") or bench.get("entry_price") or 0.0)
        bench["last_price"] = round(px_b, 4)
        bench_nav = round(float(bench["shares"]) * px_b, 2)
        bench["nav_twd"] = bench_nav
        bench["return_pct"] = round((bench_nav / cap - 1.0) * 100.0, 2) if cap > 0 else 0.0
    else:
        bench_nav = cap
        bench["nav_twd"] = cap
        bench["return_pct"] = 0.0

    s["totals"]["as_of_date"] = as_of_date or s["totals"].get("as_of_date")
    s["totals"]["market_value_twd"] = round(mv_total, 2)
    s["totals"]["total_nav_twd"] = total_nav
    s["totals"]["cum_return_pct"] = cum_ret
    s["totals"]["alpha_vs_0050_pct"] = round(cum_ret - float(bench["return_pct"]), 2)
    s["totals"]["total_dividends_twd"] = round(sum(d["amount_twd"] for d in s.get("dividends_received", [])), 2)
    s["updated_at"] = now_str or now_iso()
    return s


def _resolve_execution_price(ticker, requested_price, prices_by_ticker):
    """優先取官方收盤價；若外部委託有指定價格且偏離官方價逾 5% 則拒絕。"""
    official_px = prices_by_ticker.get(ticker)
    if official_px is not None and official_px > 0:
        if requested_price is not None and float(requested_price) > 0:
            if abs(float(requested_price) - float(official_px)) / float(official_px) > 0.05:
                raise InvalidDecisionError(
                    f"{ticker} 委託價格 {requested_price} 偏離當日官方收盤價 {official_px} 超過 5%，已拒絕"
                )
        return float(official_px)
    if requested_price is not None and float(requested_price) > 0:
        return float(requested_price)
    raise InvalidDecisionError(f"{ticker} 查無當日有效收盤價，無法成交")


def _execute_single_order(state, order, trade_date, prices_by_ticker, names, lev_set, decision_source, reason):
    """驗證並執行單筆 BUY / SELL 委託，就地更新 state 並回傳對應成交日誌列。"""
    act = str(order.get("action") or "").strip().upper()
    if act not in ("BUY", "SELL"):
        raise InvalidDecisionError(f"不支援的委託動作：{act!r}")

    ticker = str(order.get("ticker") or "").strip().upper()
    name = str(order.get("name") or names.get(ticker) or ticker)
    shares_raw = order.get("shares")
    if isinstance(shares_raw, bool) or not isinstance(shares_raw, (int, float)) or int(shares_raw) != float(shares_raw) or int(shares_raw) <= 0:
        raise InvalidDecisionError(f"{ticker} 股數必須為正整數：{shares_raw!r}")
    shares = int(shares_raw)

    if act == "BUY":
        blocked, blk_msg = is_excluded_ticker(ticker, name=name, is_leveraged=(ticker in lev_set))
        if blocked:
            raise PolicyViolationError(blk_msg)

    exec_price = _resolve_execution_price(ticker, order.get("price"), prices_by_ticker)
    gross = round(shares * exec_price, 2)
    fee, tax = calc_trade_costs(act, ticker, gross, state.get("fee_config"))

    if act == "BUY":
        total_out = round(gross + fee, 2)
        if total_out > float(state["cash_twd"]) + 1e-6:
            raise InsufficientCashError(
                f"買進 {ticker} {shares} 股需 NT$ {total_out:,.2f}（含手續費 {fee}），超過可用現金 NT$ {state['cash_twd']:,.2f}"
            )
        state["cash_twd"] = round(float(state["cash_twd"]) - total_out, 2)
        net_cash_flow = -total_out
        h = state["holdings"].get(ticker)
        if h:
            old_shares = int(h["shares"])
            new_shares = old_shares + shares
            h["shares"] = new_shares
            h["avg_cost"] = round((float(h["avg_cost"]) * old_shares + total_out) / new_shares, 4)
            h["last_price"] = round(exec_price, 4)
            h["name"] = name
        else:
            state["holdings"][ticker] = {
                "ticker": ticker, "name": name, "asset_type": classify_asset_type(ticker),
                "shares": shares, "avg_cost": round(total_out / shares, 4), "last_price": round(exec_price, 4),
                "first_buy_date": trade_date, "market_value_twd": gross, "unrealized_pnl_twd": float(-fee),
                "unrealized_pnl_pct": round((-fee / total_out) * 100.0, 2) if total_out > 0 else 0.0, "weight_pct": 0.0,
            }
        if ticker in MARKET_CAP_TICKERS and float(state.get("pending_high_div_cash_twd", 0.0)) > 0:
            state["pending_high_div_cash_twd"] = round(max(0.0, float(state["pending_high_div_cash_twd"]) - total_out), 2)
    else:
        h = state["holdings"].get(ticker)
        held_shares = int(h["shares"]) if h else 0
        if shares > held_shares:
            raise InsufficientSharesError(f"賣出 {ticker} {shares} 股超過目前庫存 {held_shares} 股")
        net_in = round(gross - fee - tax, 2)
        state["cash_twd"] = round(float(state["cash_twd"]) + net_in, 2)
        net_cash_flow = net_in
        realized = round(net_in - float(h["avg_cost"]) * shares, 2)
        state["totals"]["realized_pnl_twd"] = round(float(state["totals"].get("realized_pnl_twd", 0.0)) + realized, 2)
        rem = held_shares - shares
        if rem == 0:
            del state["holdings"][ticker]
        else:
            h["shares"] = rem
            h["last_price"] = round(exec_price, 4)

    state["totals"]["total_fees_paid_twd"] = int(state["totals"].get("total_fees_paid_twd", 0)) + fee
    state["totals"]["total_tax_paid_twd"] = int(state["totals"].get("total_tax_paid_twd", 0)) + tax
    return {
        "date": trade_date, "action": act, "ticker": ticker, "name": name, "shares": shares,
        "price": round(exec_price, 4), "gross_amount": round(gross, 2), "fee": fee, "tax": tax,
        "net_cash_flow": round(net_cash_flow, 2), "cash_after": state["cash_twd"],
        "decision_source": decision_source, "reason": reason,
    }


def validate_and_apply_decision(
    state,
    decision,
    prices_by_ticker,
    names_by_ticker=None,
    leveraged_set=None,
    force=False,
    decision_source="ai",
    now_str=None,
):
    """
    驗證並套用單日模擬決策（BUY / SELL / HOLD）。
    回傳 (new_state, log_rows)。
    """
    if not isinstance(decision, dict):
        raise InvalidDecisionError("決策必須是 JSON 物件")

    trade_date = to_iso_date(decision.get("trade_date")) or str(decision.get("trade_date") or "").strip()
    if not trade_date or len(trade_date) != 10:
        raise InvalidDecisionError(f"無效的 trade_date：{decision.get('trade_date')!r}")

    if not force and state.get("last_decision_date") == trade_date:
        raise AlreadyDecidedError(f"{trade_date} 已有決策紀錄，若要覆寫請明確加上 --force")

    names = names_by_ticker or {}
    lev_set = {str(x).upper() for x in (leveraged_set or ())}
    reason = truncate_reason(decision.get("reason"))
    orders = list(decision.get("orders") or [])

    top_action = str(decision.get("action") or ("HOLD" if not orders else "REBALANCE")).strip().upper()
    if not orders and top_action in ("BUY", "SELL") and decision.get("ticker"):
        orders = [{
            "action": top_action,
            "ticker": decision.get("ticker"),
            "shares": decision.get("shares"),
            "price": decision.get("price"),
        }]

    s = copy.deepcopy(state)
    _ensure_benchmark_initialized(s, prices_by_ticker, trade_date)
    log_rows, executed_actions = [], []

    for od in orders:
        act = str(od.get("action") or "").strip().upper()
        if act == "HOLD":
            continue
        order_reason = truncate_reason(od.get("reason")) if od.get("reason") else reason
        row = _execute_single_order(s, od, trade_date, prices_by_ticker, names, lev_set, decision_source, order_reason)
        log_rows.append(row)
        executed_actions.append(row["action"])

    # 若當日無任何實質買賣委託，記錄一筆 HOLD 日誌
    if not log_rows:
        executed_actions = ["HOLD"]
        log_rows.append({
            "date": trade_date,
            "action": "HOLD",
            "ticker": "-",
            "name": "續抱觀望",
            "shares": 0,
            "price": 0.0,
            "gross_amount": 0.0,
            "fee": 0,
            "tax": 0,
            "net_cash_flow": 0.0,
            "cash_after": s["cash_twd"],
            "decision_source": decision_source,
            "reason": reason,
        })

    # 以最新價格結算期末淨值與 0050 基準
    eff_prices = dict(prices_by_ticker)
    for row in log_rows:
        if row["ticker"] != "-" and row["price"] > 0 and row["ticker"] not in eff_prices:
            eff_prices[row["ticker"]] = row["price"]
    s = mark_to_market(s, eff_prices, trade_date, names_by_ticker=names, now_str=now_str)

    s["last_decision_date"] = trade_date
    s["last_action"] = "HOLD" if executed_actions == ["HOLD"] else (
        executed_actions[0] if len(set(executed_actions)) == 1 else "REBALANCE"
    )
    s["last_reason"] = reason
    if decision.get("briefing_md"):
        s["last_briefing_md"] = str(decision["briefing_md"])

    b = s["benchmark_0050"]
    tot = s["totals"]
    for row in log_rows:
        row["total_nav"] = tot["total_nav_twd"]
        row["cum_return_pct"] = tot["cum_return_pct"]
        row["benchmark_0050_price"] = b.get("last_price", 0.0)
        row["benchmark_0050_nav"] = b.get("nav_twd", s["initial_capital_twd"])
        row["benchmark_0050_return_pct"] = b.get("return_pct", 0.0)
        row["alpha_pct"] = tot["alpha_vs_0050_pct"]

    return s, log_rows


# ---------------------------------------------------------------------------
# 檔案讀寫與日誌
# ---------------------------------------------------------------------------
def ensure_csv_header(log_path=DEFAULT_LOG_PATH):
    if os.path.exists(log_path) and os.path.getsize(log_path) > 0:
        return
    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    with open(log_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writeheader()


def _atomic_write_text(path, text, encoding="utf-8"):
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".twfin", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as f:
            f.write(text)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def save_state(state, state_path=DEFAULT_STATE_PATH):
    text = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(state_path, text)


def load_or_init_state(state_path=DEFAULT_STATE_PATH, log_path=DEFAULT_LOG_PATH, initial_capital=INITIAL_CAPITAL_TWD):
    ensure_csv_header(log_path)
    if os.path.exists(state_path):
        with open(state_path, "r", encoding="utf-8") as f:
            return json.load(f)
    state = create_initial_state(initial_capital=initial_capital)
    save_state(state, state_path)
    return state


def append_trade_logs(log_rows, log_path=DEFAULT_LOG_PATH):
    ensure_csv_header(log_path)
    if not log_rows:
        return
    with open(log_path, "a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        for row in log_rows:
            writer.writerow({k: row.get(k, "") for k in CSV_HEADERS})


def read_trade_logs(log_path=DEFAULT_LOG_PATH):
    if not os.path.exists(log_path):
        return []
    with open(log_path, "r", encoding="utf-8-sig", newline="") as f:
        return [dict(r) for r in csv.DictReader(f)]


# 資料快照與大盤走勢收集已移至 backend/paper_portfolio_data.py 並於上方 re-export
def mark_to_market_from_db(
    conn=None,
    state_path=DEFAULT_STATE_PATH,
    log_path=DEFAULT_LOG_PATH,
    data_json_path=DEFAULT_DATA_JSON_PATH,
):
    """初始化帳本、結算最新除息現金，並依最新市場價格更新總淨值與 0050 基準。"""
    state = load_or_init_state(state_path=state_path, log_path=log_path)
    snap = collect_market_snapshot(conn=conn, data_json_path=data_json_path)
    state, div_applied = apply_dividends(state, snap["dividends"], snap["prices"], snap["as_of_date"])
    state = mark_to_market(state, snap["prices"], snap["as_of_date"], names_by_ticker=snap["names"])
    save_state(state, state_path)
    return {"state": state, "snapshot": snap, "dividends_applied": div_applied}


def prepare_brief_payload(
    conn=None,
    state_path=DEFAULT_STATE_PATH,
    log_path=DEFAULT_LOG_PATH,
    data_json_path=DEFAULT_DATA_JSON_PATH,
):
    """執行盤後對帳與除息入帳後，打包精簡 JSON 供 AI 經理或人工判讀。"""
    res = mark_to_market_from_db(conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path)
    snap = res["snapshot"]
    state = res["state"]
    trade_dates = [
        to_iso_date(r.get("date"))
        for r in read_trade_logs(log_path)
        if str(r.get("action") or "").upper() in ("BUY", "SELL") and to_iso_date(r.get("date"))
    ]
    last_trade_date = max(trade_dates) if trade_dates else None
    return {
        "as_of_date": snap["as_of_date"],
        "already_decided_today": state.get("last_decision_date") == snap["as_of_date"],
        "last_trade_date": last_trade_date,
        "dividends_applied_today": res["dividends_applied"],
        "portfolio": {
            "initial_capital_twd": state["initial_capital_twd"],
            "cash_twd": state["cash_twd"],
            "pending_high_div_cash_twd": state.get("pending_high_div_cash_twd", 0.0),
            "holdings": list(state["holdings"].values()),
            "totals": state["totals"],
            "benchmark_0050": state["benchmark_0050"],
            "last_decision_date": state.get("last_decision_date"),
            "last_action": state.get("last_action"),
            "last_reason": state.get("last_reason"),
        },
        "market_index": snap["market_index"],
        "institutional_flows_5d": snap["institutional_flows_5d"],
        "tracked_assets": snap["tracked_assets"],
        "macro_highlights": snap["macro_highlights"],
        "rebalance_alerts": compute_risk_and_guardrails(state, {"portfolio_nav": [], "benchmark_0050_nav": []})["rebalance_alerts"],
        "policy": state["policy"],
    }


def _nav_mdd_pct(navs):
    if not navs or len(navs) < 2:
        return None
    peak = float(navs[0] or 0)
    if peak <= 0:
        return None
    mdd = 0.0
    for v in navs:
        val = float(v or 0)
        if val <= 0:
            continue
        if val > peak:
            peak = val
        dd = val / peak - 1.0
        if dd < mdd:
            mdd = dd
    return round(mdd * 100.0, 2)


def _nav_vol_and_sharpe(navs, rf_annual=0.017):
    if not navs or len(navs) < 6:
        return None, None
    rets = [navs[i] / navs[i - 1] - 1.0 for i in range(1, len(navs)) if navs[i - 1] and navs[i]]
    if len(rets) < 5:
        return None, None
    sd = statistics.pstdev(rets)
    vol_ann = sd * math.sqrt(252.0)
    if vol_ann <= 0:
        return 0.0, None
    mean_ann = statistics.mean(rets) * 252.0
    sharpe = (mean_ann - rf_annual) / vol_ann
    return round(vol_ann * 100.0, 2), round(sharpe, 2)


def compute_risk_and_guardrails(state, curve):
    """計算模擬投組 MDD、年化波動度、夏普值，以及單一持股集中度／高股息再投入／現金緩衝護欄提示。"""
    p_navs = (curve or {}).get("portfolio_nav") or []
    b_navs = (curve or {}).get("benchmark_0050_nav") or []
    p_mdd = _nav_mdd_pct(p_navs)
    b_mdd = _nav_mdd_pct(b_navs)
    p_vol, p_sharpe = _nav_vol_and_sharpe(p_navs)
    _b_vol, b_sharpe = _nav_vol_and_sharpe(b_navs)

    holdings = list((state.get("holdings") or {}).values())
    max_holding = max(holdings, key=lambda h: float(h.get("weight_pct") or 0.0), default=None)
    max_weight_pct = round(float(max_holding.get("weight_pct") or 0.0), 2) if max_holding else 0.0
    max_weight_ticker = max_holding.get("ticker") if max_holding else None
    nav = float((state.get("totals") or {}).get("total_nav_twd") or state.get("initial_capital_twd") or INITIAL_CAPITAL_TWD)
    cash_weight_pct = round(float(state.get("cash_twd") or 0.0) / nav * 100.0, 2) if nav > 0 else 100.0

    alerts = []
    if max_weight_pct > 35.0 and max_weight_ticker:
        alerts.append({
            "code": "HIGH_CONCENTRATION",
            "level": "warn",
            "message": f"單一持股 {max_weight_ticker} 權重達 {max_weight_pct:.1f}%（超過 35% 集中度警戒線），建議評估分批再平衡。",
        })
    pending_div = float(state.get("pending_high_div_cash_twd") or 0.0)
    if pending_div >= 10000.0:
        alerts.append({
            "code": "PENDING_DIVIDEND_REINVEST",
            "level": "info",
            "message": f"待再投入高股息現金已累積 NT$ {pending_div:,.0f}，建議優先評估再投入市值型 ETF（0050 / 006208）。",
        })
    if holdings and cash_weight_pct < 10.0:
        alerts.append({
            "code": "LOW_CASH_BUFFER",
            "level": "warn",
            "message": f"可用現金比重僅剩 {cash_weight_pct:.1f}%（低於 10% 緩衝水位），新增買進宜審慎。",
        })

    return {
        "sample_days": len(p_navs),
        "portfolio_mdd_pct": p_mdd,
        "benchmark_0050_mdd_pct": b_mdd,
        "portfolio_vol_pct": p_vol,
        "portfolio_sharpe": p_sharpe,
        "benchmark_0050_sharpe": b_sharpe,
        "max_weight_pct": max_weight_pct,
        "max_weight_ticker": max_weight_ticker,
        "cash_weight_pct": cash_weight_pct,
        "rebalance_alerts": alerts,
    }


def format_briefing_markdown(state):
    """依使用者指定格式產生每日模擬簡報 Markdown。"""
    tot = state.get("totals") or {}
    bench = state.get("benchmark_0050") or {}
    nav = float(tot.get("total_nav_twd") or state.get("initial_capital_twd") or 0)
    ret = float(tot.get("cum_return_pct") or 0)
    b_nav = float(bench.get("nav_twd") or state.get("initial_capital_twd") or 0)
    b_ret = float(bench.get("return_pct") or 0)
    alpha = float(tot.get("alpha_vs_0050_pct") or 0)
    as_of = tot.get("as_of_date") or state.get("last_decision_date") or "尚未結算"
    holdings = list((state.get("holdings") or {}).values())
    hold_txt = (
        "、".join(f"{h['ticker']} {h.get('name', '')} {h['shares']}股（均價 {h['avg_cost']} / 現價 {h['last_price']} / 權重 {h.get('weight_pct', 0)}%）" for h in holdings)
        if holdings else "空手（現金 100%）"
    )
    return "\n".join([
        f"### 【台股長天期模擬投組盤後簡報｜{as_of}】",
        f"- **目前總資產與累積報酬率**：NT$ {nav:,.0f}（累積報酬 `{ret:+.2f}%`｜可用現金 NT$ {state.get('cash_twd', 0):,.0f}｜累積已領股息 NT$ {tot.get('total_dividends_twd', 0):,.0f}）",
        f"- **與同期買進持有 0050 對照**：0050 含息基準淨值 NT$ {b_nav:,.0f}（`{b_ret:+.2f}%`）｜投組超額報酬 `{alpha:+.2f}%`",
        f"- **今日操作與理由**：`{state.get('last_action') or '尚未執行'}` — {state.get('last_reason') or '尚未記錄今日決策'}",
        f"- **目前持股明細**：{hold_txt}",
        f"- **後續觀察重點與風險提示**：留意美國費半（SOX）與美債殖利率變化、外資期現貨籌碼延續性，以及待再投入高股息現金（NT$ {state.get('pending_high_div_cash_twd', 0):,.0f}）於市值型 ETF 估值回落時之配置節奏。",
    ])


def load_paper_portfolio_payload(state_path=None, log_path=None, data_json_path=DEFAULT_DATA_JSON_PATH):
    """提供給 server.py / 前端儀表板的完整模擬投組 payload。"""
    if state_path is None or log_path is None:
        d_state, d_log = get_default_paths()
        state_path = state_path or d_state
        log_path = log_path or d_log
    taiex_series = collect_taiex_series(data_json_path=data_json_path)
    if not os.path.exists(state_path):
        state = create_initial_state()
        empty_curve = {"dates": [], "portfolio_nav": [], "benchmark_0050_nav": [], "portfolio_ret_pct": [], "benchmark_ret_pct": []}
        return {
            "available": False,
            "state": state,
            "logs": [],
            "curve": empty_curve,
            "taiex_series": taiex_series,
            "risk_metrics": compute_risk_and_guardrails(state, empty_curve),
        }

    with open(state_path, "r", encoding="utf-8") as f:
        state = json.load(f)
    raw_logs = read_trade_logs(log_path)

    # 曲線依日期彙整，每日取最後一筆操作後淨值
    daily = {}
    for r in raw_logs:
        dt = r.get("date")
        if not dt:
            continue
        try:
            daily[dt] = {
                "p_nav": float(r.get("total_nav") or state["initial_capital_twd"]),
                "b_nav": float(r.get("benchmark_0050_nav") or state["initial_capital_twd"]),
                "p_ret": float(r.get("cum_return_pct") or 0.0),
                "b_ret": float(r.get("benchmark_0050_return_pct") or 0.0),
            }
        except (TypeError, ValueError):
            continue

    sorted_dates = sorted(daily)
    curve = {
        "dates": sorted_dates,
        "portfolio_nav": [daily[d]["p_nav"] for d in sorted_dates],
        "benchmark_0050_nav": [daily[d]["b_nav"] for d in sorted_dates],
        "portfolio_ret_pct": [daily[d]["p_ret"] for d in sorted_dates],
        "benchmark_ret_pct": [daily[d]["b_ret"] for d in sorted_dates],
    }

    return {
        "available": True,
        "state": state,
        "logs": list(reversed(raw_logs)),
        "curve": curve,
        "taiex_series": taiex_series,
        "risk_metrics": compute_risk_and_guardrails(state, curve),
    }


def sync_data_json(state_path=DEFAULT_STATE_PATH, log_path=DEFAULT_LOG_PATH, data_json_path=DEFAULT_DATA_JSON_PATH):
    """僅更新 docs/data.json 的 paper_portfolio 欄位，保留既有的雲端即時資料快照。"""
    if not os.path.exists(data_json_path):
        return False
    with open(data_json_path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    payload["paper_portfolio"] = load_paper_portfolio_payload(
        state_path=state_path, log_path=log_path, data_json_path=data_json_path
    )
    # 與 export_standalone.serialize_data 一致採用精簡單行 JSON，避免體積膨脹與整檔 diff 震盪
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    _atomic_write_text(data_json_path, serialized)
    return True


def decision_from_env(env=None):
    """從環境變數（INPUT_*）組裝單筆手動決策，供 GitHub Actions 安全接收 workflow_dispatch 參數。"""
    e = os.environ if env is None else env
    action = str(e.get("INPUT_ACTION") or "HOLD").strip().upper()
    if action not in ("HOLD", "BUY", "SELL"):
        raise InvalidDecisionError(f"不支援的 action：{action!r}")

    trade_date = str(e.get("INPUT_TRADE_DATE") or "").strip()
    reason = str(e.get("INPUT_REASON") or "").strip()
    force = str(e.get("INPUT_FORCE") or "").strip().lower() in ("1", "true", "yes", "on")

    orders = []
    if action in ("BUY", "SELL"):
        ticker = str(e.get("INPUT_TICKER") or "").strip().upper()
        if not ticker:
            raise InvalidDecisionError(f"{action} 委託必須指定標的代號")
        shares_raw = str(e.get("INPUT_SHARES") or "").strip()
        try:
            shares_float = float(shares_raw)
            shares = int(shares_float)
        except ValueError as exc:
            raise InvalidDecisionError(f"股數必須為正整數：{shares_raw!r}") from exc
        if shares <= 0 or shares != shares_float:
            raise InvalidDecisionError(f"股數必須為正整數：{shares_raw!r}")
        order = {"action": action, "ticker": ticker, "shares": shares}
        price_raw = str(e.get("INPUT_PRICE") or "").strip()
        if price_raw:
            try:
                px = float(price_raw)
            except ValueError as exc:
                raise InvalidDecisionError(f"成交價格式無效：{price_raw!r}") from exc
            if px <= 0:
                raise InvalidDecisionError(f"成交價必須大於 0：{price_raw!r}")
            order["price"] = px
        orders.append(order)

    return {
        "trade_date": trade_date,
        "action": action,
        "orders": orders,
        "reason": reason,
    }, force


# ---------------------------------------------------------------------------
# CLI 介面
# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="長天期台股模擬投資組合帳本引擎")
    ap.add_argument("--init", action="store_true", help="初始化 portfolio_state.json 與 trade_log.csv")
    ap.add_argument("--prepare-brief", action="store_true", help="執行除息與淨值對帳，並輸出今日市場與持倉摘要 JSON")
    ap.add_argument("--mark-to-market", action="store_true", help="僅依最新市場資料更新除息與淨值")
    ap.add_argument("--apply-decision", metavar="PATH_OR_JSON", help="套用決策 JSON 檔案或 JSON 字串並寫入帳本與日誌")
    ap.add_argument("--apply-env", action="store_true", help="由環境變數 INPUT_* 讀取決策並寫入帳本與 docs/data.json")
    ap.add_argument("--summary", action="store_true", help="輸出目前模擬投組簡報 Markdown")
    ap.add_argument("--sync-data-json", action="store_true", help="僅更新 docs/data.json 內的 paper_portfolio 欄位")
    ap.add_argument("--source", default=None, help="決策來源標記 (ai_local / ai_cloud / web_cloud / manual)")
    ap.add_argument("--force", action="store_true", help="允許同日重複覆寫決策")
    ap.add_argument("--out", metavar="PATH", help="搭配 --prepare-brief 將摘要 JSON 寫入指定檔案")
    ap.add_argument("--state-path", default=DEFAULT_STATE_PATH)
    ap.add_argument("--log-path", default=DEFAULT_LOG_PATH)
    args = ap.parse_args(argv)

    if args.init:
        state = load_or_init_state(state_path=args.state_path, log_path=args.log_path)
        print(json.dumps({"status": "ok", "state_path": args.state_path, "cash_twd": state["cash_twd"]}, ensure_ascii=False))
        return

    if args.mark_to_market:
        res = mark_to_market_from_db(state_path=args.state_path, log_path=args.log_path)
        print(json.dumps({
            "status": "ok",
            "as_of_date": res["state"]["totals"]["as_of_date"],
            "total_nav_twd": res["state"]["totals"]["total_nav_twd"],
            "benchmark_0050_nav": res["state"]["benchmark_0050"]["nav_twd"],
            "dividends_applied": res["dividends_applied"],
        }, ensure_ascii=False))
        return

    if args.prepare_brief:
        brief = prepare_brief_payload(state_path=args.state_path, log_path=args.log_path)
        text = json.dumps(brief, ensure_ascii=False, indent=2)
        if args.out:
            os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(text + "\n")
            print(f"Prepared brief written to: {args.out}")
        else:
            print(text)
        return

    if args.apply_decision:
        raw = args.apply_decision.strip()
        if os.path.exists(raw):
            with open(raw, "r", encoding="utf-8") as f:
                decision = json.load(f)
        else:
            decision = json.loads(raw)

        res = mark_to_market_from_db(state_path=args.state_path, log_path=args.log_path)
        snap = res["snapshot"]
        new_state, rows = validate_and_apply_decision(
            res["state"],
            decision,
            prices_by_ticker=snap["prices"],
            names_by_ticker=snap["names"],
            leveraged_set=snap["leveraged_codes"],
            force=args.force,
            decision_source=args.source or "ai_local",
        )
        save_state(new_state, args.state_path)
        append_trade_logs(rows, args.log_path)
        print(json.dumps({
            "status": "ok",
            "date": new_state["last_decision_date"],
            "action": new_state["last_action"],
            "total_nav_twd": new_state["totals"]["total_nav_twd"],
            "cum_return_pct": new_state["totals"]["cum_return_pct"],
            "benchmark_0050_nav": new_state["benchmark_0050"]["nav_twd"],
            "alpha_vs_0050_pct": new_state["totals"]["alpha_vs_0050_pct"],
            "rows_written": len(rows),
        }, ensure_ascii=False))
        return

    if args.apply_env:
        res = mark_to_market_from_db(state_path=args.state_path, log_path=args.log_path)
        snap = res["snapshot"]
        decision, env_force = decision_from_env()
        if not decision.get("trade_date"):
            decision["trade_date"] = snap["as_of_date"]
        new_state, rows = validate_and_apply_decision(
            res["state"],
            decision,
            prices_by_ticker=snap["prices"],
            names_by_ticker=snap["names"],
            leveraged_set=snap["leveraged_codes"],
            force=(env_force or args.force),
            decision_source=args.source or "web_cloud",
        )
        if not decision.get("briefing_md"):
            new_state["last_briefing_md"] = format_briefing_markdown(new_state)
        save_state(new_state, args.state_path)
        append_trade_logs(rows, args.log_path)
        if args.state_path == DEFAULT_STATE_PATH:
            sync_data_json(state_path=args.state_path, log_path=args.log_path)
        summary_md = new_state.get("last_briefing_md") or format_briefing_markdown(new_state)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as sf:
                sf.write("\n" + summary_md + "\n")
        print(json.dumps({
            "status": "ok",
            "date": new_state["last_decision_date"],
            "action": new_state["last_action"],
            "total_nav_twd": new_state["totals"]["total_nav_twd"],
            "cum_return_pct": new_state["totals"]["cum_return_pct"],
            "benchmark_0050_nav": new_state["benchmark_0050"]["nav_twd"],
            "alpha_vs_0050_pct": new_state["totals"]["alpha_vs_0050_pct"],
            "rows_written": len(rows),
        }, ensure_ascii=False))
        return

    if args.summary:
        state = load_or_init_state(state_path=args.state_path, log_path=args.log_path)
        print(format_briefing_markdown(state))
        return

    if args.sync_data_json:
        ok = sync_data_json(state_path=args.state_path, log_path=args.log_path)
        print(json.dumps({"status": "ok" if ok else "missing_data_json"}, ensure_ascii=False))
        return

    ap.print_help()


if __name__ == "__main__":
    main()
