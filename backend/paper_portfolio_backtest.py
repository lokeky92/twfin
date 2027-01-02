"""
長天期台股模擬投組 v2 — 零未來資料（Zero-Lookahead）Walk-Forward 歷史回測引擎

設計目標：
1. 零未來資料鐵律（Zero-Lookahead）：
   - 任何交易日 d_t 的訊號、目標權重、再平衡觸發與標的分數，嚴格僅使用日期 < d_t 之歷史資料
     （收盤價、加權指數、FRED 總經、外資籌碼與已生效之分割事件）。
   - 除息與分割事件於生效日開盤前結算；停牌期間標的禁止交易並沿用前收盤估值。
2. 真實台股交易成本與整數股數（與 backend/paper_portfolio.py 公式 100% 一致）：
   - 初始資金 NT$ 1,000,000
   - 手續費 0.1425% × 6 折，最低 NT$ 1（支援盤中零股整數股 >= 1）
   - 賣出證交稅：ETF 0.1%、個股 0.3%
3. 三組策略同場比較：
   - Baseline A：首日 100% 買進持有 0050（含息再投入；除息現金可買 >= 1 股即再投入）
   - Baseline B：忠實重現現行 backend/paper_portfolio_rules.py（40/20/20 + 20% 現金底線 +
                 pending_div >= 10,000 + LOW_CASH_BUFFER + 現行分類含 0052 重複計入）
   - Candidate v2：彈性滿倉輪動（不留現金、修正 0052 重複分類、三大類動態彈性區間、
                 同日一賣一買零現金換股、股息零股再投入、穿透式 2330 曝險軟警戒）
4. 純 Python 3.11+ 標準庫實作，無第三方套件依賴，支援模組匯入與 CLI 執行。
"""
import argparse
import bisect
import copy
from dataclasses import dataclass, field
from datetime import date
import json
import math
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import safe_float  # noqa: E402
import etf_live  # noqa: E402
from paper_portfolio import (  # noqa: E402
    BAND_PROFILES,
    BENCHMARK_TICKER,
    DEFAULT_FEE_CONFIG,
    DEFAULT_TSMC_WEIGHTS,
    HIGH_DIVIDEND_TICKERS,
    INITIAL_CAPITAL_TWD,
    KNOWN_TW_ETF_SPLITS,
    MARKET_CAP_TICKERS,
    SEMI_CORE_ETF_TICKERS,
    calc_trade_costs,
    classify_asset_type,
    compute_dynamic_target_weights,
    compute_regime_signal_from_series,
    compute_tsmc_lookthrough_pct,
    is_excluded_ticker,
    project_weights_to_bands,
)
from paper_portfolio_data import CORE_UNIVERSE  # noqa: E402

# ---------------------------------------------------------------------------
# 分類常數與穿透式台積電 (2330) 權重表（與 backend/paper_portfolio.py 單一來源對齊）
# ---------------------------------------------------------------------------
V2_MARKET_CAP_TICKERS = MARKET_CAP_TICKERS
V2_SEMI_CORE_TICKERS = SEMI_CORE_ETF_TICKERS
V2_HIGH_DIV_TICKERS = HIGH_DIVIDEND_TICKERS

V2_CATEGORIES = (
    ("market_cap", "市值型核心", V2_MARKET_CAP_TICKERS),
    ("semi_core", "半導體核心", V2_SEMI_CORE_TICKERS),
    ("high_div", "高股息防禦", V2_HIGH_DIV_TICKERS),
)

DEFAULT_TICKER_NAMES = {
    "0050": "元大台灣50",
    "006208": "富邦台50",
    "0052": "富邦科技",
    "2330": "台積電",
    "00891": "中信關鍵半導體",
    "00713": "元大台灣高息低波",
    "0056": "元大高股息",
    "00878": "國泰永續高股息",
    "00919": "群益台灣精選高息",
}

# 站內靜態 ETF 特性（用於點時間 Model A 代理計算）
DEFAULT_ETF_STATIC = {
    "0050": {"ter": 0.14, "tracking_error": 0.08, "top10": 77.9, "max_single": 56.8},
    "006208": {"ter": 0.15, "tracking_error": 0.09, "top10": 78.0, "max_single": 56.9},
    "0052": {"ter": 0.15, "tracking_error": 0.12, "top10": 81.6, "max_single": 63.2},
    "00891": {"ter": 0.40, "tracking_error": 0.25, "top10": 65.5, "max_single": 20.4},
    "00713": {"ter": 0.30, "tracking_error": 0.22, "top10": 35.0, "max_single": 6.8},
    "0056": {"ter": 0.30, "tracking_error": 0.20, "top10": 32.0, "max_single": 4.2},
    "00878": {"ter": 0.25, "tracking_error": 0.18, "top10": 34.0, "max_single": 5.1},
    "00919": {"ter": 0.30, "tracking_error": 0.22, "top10": 52.0, "max_single": 10.5},
}

RF_ANNUAL_DEFAULT = 0.017


@dataclass
class BacktestDataset:
    """回測資料集（均以 ISO YYYY-MM-DD 字串索引）。"""

    prices: dict  # {ticker: {date: close_price}}
    taiex: dict = field(default_factory=dict)  # {date: close_index}
    volumes: dict = field(default_factory=dict)  # {ticker: {date: shares}}
    turnovers: dict = field(default_factory=dict)  # {ticker: {date: twd}}
    dividends: list = field(default_factory=list)  # [(ticker, ex_date, cash_per_unit)]
    splits: list = field(default_factory=list)  # [(ticker, split_date, ratio)]
    macro: dict = field(default_factory=dict)  # {series_id: {date: value}}
    foreign_flows: dict = field(default_factory=dict)  # {date: foreign_net_billion}
    names: dict = field(default_factory=lambda: dict(DEFAULT_TICKER_NAMES))
    tsmc_weights: dict = field(default_factory=lambda: dict(DEFAULT_TSMC_WEIGHTS))
    etf_static: dict = field(default_factory=lambda: copy.deepcopy(DEFAULT_ETF_STATIC))

    def all_trading_dates(self):
        """回傳聯集交易日清單（升冪排序）。優先以 TAIEX 與 0050 聯集作為台股開市日曆。"""
        days = set(self.taiex.keys())
        for tmap in self.prices.values():
            days.update(tmap.keys())
        return sorted(days)


@dataclass
class BearCashValveConfig:
    """v2.1 熊市現金閥設定（平時 100% 滿倉；明確熊市切出目標真現金；止穩遲滯回補至 100%）。"""

    target_cash_pct: float = 20.0
    open_regime_score: float = -0.55
    open_bias60_pct: float = -6.0
    open_vix: float = 25.0
    close_regime_score: float = -0.15
    close_vix: float = 22.0
    close_require_above_ma20: bool = True
    close_require_above_ma60: bool = True
    label: str = "standard"


BEAR_VALVE_THRESHOLD_PRESETS = {
    "strict": {
        "label": "嚴格門檻(晚開早關)",
        "open_regime_score": -0.65,
        "open_bias60_pct": -8.0,
        "open_vix": 28.0,
        "close_regime_score": -0.25,
        "close_vix": 24.0,
    },
    "standard": {
        "label": "標準門檻(預設)",
        "open_regime_score": -0.55,
        "open_bias60_pct": -6.0,
        "open_vix": 25.0,
        "close_regime_score": -0.15,
        "close_vix": 22.0,
    },
    "loose": {
        "label": "寬鬆門檻(早開晚關)",
        "open_regime_score": -0.45,
        "open_bias60_pct": -4.5,
        "open_vix": 22.0,
        "close_regime_score": -0.05,
        "close_vix": 20.0,
    },
}

DEFAULT_5Y_SEGMENTS = (
    ("2022_bear", "2022 熊市年", "2022-01-01", "2022-12-31"),
    ("2023_recovery", "2023 復甦年", "2023-01-01", "2023-12-31"),
    ("2024_2026_bull_pullback", "2024–2026 多頭＋急跌期", "2024-01-01", "2026-12-31"),
)


@dataclass
class V2PolicyConfig:
    """Candidate v2 / v2.1 彈性滿倉輪動策略參數。"""

    band_profile: str = "standard"
    custom_bands: dict = None
    cooldown_trading_days: int = 20
    min_trade_amount_twd: float = 50_000.0
    min_drift_pct: float = 5.0
    dividend_reinvest_threshold_twd: float = 2_500.0
    tsmc_soft_warning_pct: float = 45.0
    market_cap_primary: str = "0050"
    semi_core_primary: str = "0052"
    high_div_split: tuple = (("00713", 0.60), ("0056", 0.40))
    defensive_high_div_ticker: str = "00713"
    min_leg_amount_twd: float = 5_000.0
    include_foreign_flow: bool = True
    bear_cash_valve: BearCashValveConfig = None

    def resolved_bands(self):
        if self.custom_bands:
            return copy.deepcopy(self.custom_bands)
        if self.band_profile not in BAND_PROFILES:
            raise ValueError(f"不支援的 band_profile：{self.band_profile!r}")
        return copy.deepcopy(BAND_PROFILES[self.band_profile])


def make_production_v2_policy(band_profile="standard", bear_cash_valve=None):
    """建立與現行上線 v2 預設一致的政策（CD30 / Min60k / 6% / Div3k / 00713 70% + 0056 30%）。"""
    return V2PolicyConfig(
        band_profile=band_profile,
        cooldown_trading_days=30,
        min_trade_amount_twd=60_000.0,
        min_drift_pct=6.0,
        dividend_reinvest_threshold_twd=3_000.0,
        tsmc_soft_warning_pct=45.0,
        high_div_split=(("00713", 0.70), ("0056", 0.30)),
        include_foreign_flow=False,
        bear_cash_valve=bear_cash_valve,
    )


def make_bear_valve_config(target_cash_pct=20.0, preset="standard", **overrides):
    """依預設門檻檔位（strict / standard / loose）建立 BearCashValveConfig。"""
    if preset not in BEAR_VALVE_THRESHOLD_PRESETS:
        raise ValueError(f"不支援的 bear valve preset：{preset!r}")
    p = BEAR_VALVE_THRESHOLD_PRESETS[preset]
    cfg = BearCashValveConfig(
        target_cash_pct=float(target_cash_pct),
        open_regime_score=float(p["open_regime_score"]),
        open_bias60_pct=float(p["open_bias60_pct"]),
        open_vix=float(p["open_vix"]),
        close_regime_score=float(p["close_regime_score"]),
        close_vix=float(p["close_vix"]),
        label=f"{preset}({p['label']})",
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


# ---------------------------------------------------------------------------
# 零未來資料工具：分割檢查、點時間價格還原、總經查詢、點時間 ETF 評分
# ---------------------------------------------------------------------------
def detect_unrecorded_splits(prices, known_splits=(), jump_threshold=0.35):
    """
    掃描價格序列，找出未登錄於 known_splits 的大幅跳動（|p[t]/p[t-1] - 1| > jump_threshold）。
    回傳 [(ticker, prev_date, prev_price, cur_date, cur_price, ratio)]。
    """
    known_set = {(str(t).upper(), str(d)[:10]) for t, d, _r in (known_splits or ())}
    anomalies = []
    for ticker, pmap in sorted((prices or {}).items()):
        ordered = sorted((d, float(p)) for d, p in pmap.items() if p and float(p) > 0)
        for i in range(1, len(ordered)):
            d0, p0 = ordered[i - 1]
            d1, p1 = ordered[i]
            if abs(p1 / p0 - 1.0) > jump_threshold:
                if (str(ticker).upper(), d1) not in known_set:
                    anomalies.append((ticker, d0, p0, d1, p1, round(p0 / p1, 4)))
    return anomalies


class _PointInTimeIndex:
    """
    預先將各序列按日期排序，提供 O(log N) 嚴格 `< as_of_date` 查詢介面，
    從資料結構層面保證絕不可能讀取到 >= as_of_date 的未來資料。
    """

    def __init__(self, dataset):
        self.ds = dataset
        self.price_dates = {}
        self.price_vals = {}
        self.vol_vals = {}
        self.turn_vals = {}
        for ticker, pmap in (dataset.prices or {}).items():
            items = sorted((d, float(p)) for d, p in pmap.items() if p and float(p) > 0)
            self.price_dates[ticker] = [d for d, _ in items]
            self.price_vals[ticker] = [p for _, p in items]
            vmap = (dataset.volumes or {}).get(ticker) or {}
            tmap = (dataset.turnovers or {}).get(ticker) or {}
            self.vol_vals[ticker] = [safe_float(vmap.get(d)) for d, _ in items]
            self.turn_vals[ticker] = [safe_float(tmap.get(d)) for d, _ in items]

        t_items = sorted((d, float(v)) for d, v in (dataset.taiex or {}).items() if v and float(v) > 0)
        self.taiex_dates = [d for d, _ in t_items]
        self.taiex_vals = [v for _, v in t_items]

        self.macro_dates = {}
        self.macro_vals = {}
        for sid, mmap in (dataset.macro or {}).items():
            m_items = sorted((d, float(v)) for d, v in mmap.items() if safe_float(v) is not None)
            self.macro_dates[sid] = [d for d, _ in m_items]
            self.macro_vals[sid] = [v for _, v in m_items]

        f_items = sorted((d, float(v)) for d, v in (dataset.foreign_flows or {}).items() if safe_float(v) is not None)
        self.flow_dates = [d for d, _ in f_items]
        self.flow_vals = [v for _, v in f_items]

        self.splits_by_ticker = {}
        for ticker, sdate, ratio in (dataset.splits or ()):
            if ratio and float(ratio) > 0:
                self.splits_by_ticker.setdefault(str(ticker).upper(), []).append((str(sdate)[:10], float(ratio)))
        for lst in self.splits_by_ticker.values():
            lst.sort()

    def split_adjusted_closes_before(self, ticker, as_of_date, limit=260):
        """
        回傳嚴格早於 as_of_date 的 [(date, split_adjusted_close, vol, turnover)]（最多取最近 limit 筆）。
        套用 split_date <= as_of_date 之已公告並於當日開盤生效的分割事件（絕不偷看 > as_of_date 的未來分割），
        確保分割恢復交易當日開盤估值與昨日收盤對齊至同一股本口徑。
        """
        dates = self.price_dates.get(ticker)
        if not dates:
            return []
        end_idx = bisect.bisect_left(dates, as_of_date)
        if end_idx <= 0:
            return []
        start_idx = max(0, end_idx - limit) if limit else 0
        vals = self.price_vals[ticker]
        vols = self.vol_vals[ticker]
        turns = self.turn_vals[ticker]
        known_splits = [
            (sd, r) for sd, r in self.splits_by_ticker.get(ticker, ()) if sd <= as_of_date
        ]
        out = []
        for i in range(start_idx, end_idx):
            d = dates[i]
            px = vals[i]
            # 若已有早於 as_of_date 且晚於 d 的分割事件，將歷史價依該倍數向後對齊至當下口徑
            for sd, r in known_splits:
                if d < sd:
                    px = px / r
            out.append((d, px, vols[i], turns[i]))
        return out

    def taiex_before(self, as_of_date, limit=260):
        end_idx = bisect.bisect_left(self.taiex_dates, as_of_date)
        if end_idx <= 0:
            return []
        start_idx = max(0, end_idx - limit) if limit else 0
        return [(self.taiex_dates[i], self.taiex_vals[i]) for i in range(start_idx, end_idx)]

    def macro_before(self, series_id, as_of_date, limit=30):
        dates = self.macro_dates.get(series_id)
        if not dates:
            return []
        end_idx = bisect.bisect_left(dates, as_of_date)
        if end_idx <= 0:
            return []
        start_idx = max(0, end_idx - limit) if limit else 0
        vals = self.macro_vals[series_id]
        return [(dates[i], vals[i]) for i in range(start_idx, end_idx)]

    def flows_before(self, as_of_date, limit=5):
        end_idx = bisect.bisect_left(self.flow_dates, as_of_date)
        if end_idx <= 0:
            return []
        start_idx = max(0, end_idx - limit) if limit else 0
        return [(self.flow_dates[i], self.flow_vals[i]) for i in range(start_idx, end_idx)]


def compute_regime_signal(pit, as_of_date, policy=None, include_foreign_flow=True):
    """
    嚴格無未來資料（僅用 < as_of_date）計算複合景氣/風險情緒訊號，
    委派至單一來源 compute_regime_signal_from_series，確保回測與實盤零漂移。
    """
    pol = policy or V2PolicyConfig()
    tx = pit.taiex_before(as_of_date, limit=130)
    vix_pts = pit.macro_before("VIXCLS", as_of_date, limit=25)
    dgs10_pts = pit.macro_before("DGS10", as_of_date, limit=25)
    mcap_ser = pit.split_adjusted_closes_before(pol.market_cap_primary, as_of_date, limit=80)
    semi_ser = pit.split_adjusted_closes_before(pol.semi_core_primary, as_of_date, limit=80)
    hdiv_ser = pit.split_adjusted_closes_before(pol.defensive_high_div_ticker, as_of_date, limit=80)
    flows = pit.flows_before(as_of_date, limit=5)

    res = compute_regime_signal_from_series(
        taiex_closes=[c for _d, c in tx],
        vix_val=vix_pts[-1][1] if vix_pts else None,
        dgs10_vals=[v for _d, v in dgs10_pts],
        mcap_closes=[x[1] for x in mcap_ser],
        semi_closes=[x[1] for x in semi_ser],
        hdiv_closes=[x[1] for x in hdiv_ser],
        foreign_flows_5d=[{"date": d, "foreign_billion": v} for d, v in reversed(flows)],
        include_foreign_flow=include_foreign_flow,
    )
    return {
        "regime_score": res["regime_score"],
        "semi_tilt": res["semi_tilt"],
        "components": res["components"],
        "signals_used": res["signals_used"],
    }


def compute_pit_etf_scores(pit, as_of_date):
    """
    以嚴格 < as_of_date 之官方資料重算站內 ETF 雙軌評分（Model A / Model B 代理），
    供 Baseline B 忠實執行 paper_portfolio_rules.py 決策。
    """
    tx_rows = pit.taiex_before(as_of_date, limit=260)
    taiex_m = None
    if tx_rows:
        taiex_m = etf_live.compute_metrics([(d, c, None, None) for d, c in tx_rows])
        closes_tx = [c for _d, c in tx_rows]
        if len(closes_tx) >= 16:
            r20 = etf_live._returns(closes_tx[-21:])
            taiex_m["vol_20d"] = round(statistics.pstdev(r20) * math.sqrt(252.0) * 100.0, 2) if len(r20) >= 15 else None

    core_0050 = [(d, c) for d, c, _v, _t in pit.split_adjusted_closes_before("0050", as_of_date, limit=260)]
    out = {}
    for code in CORE_UNIVERSE:
        ser = pit.split_adjusted_closes_before(code, as_of_date, limit=260)
        if not ser:
            continue
        last_close = ser[-1][1]
        prev_close = ser[-2][1] if len(ser) >= 2 else None
        chg_pct = round((last_close / prev_close - 1.0) * 100.0, 2) if prev_close else 0.0
        if classify_asset_type(code) == "STOCK":
            out[code] = {
                "ticker": code,
                "name": pit.ds.names.get(code, code),
                "asset_type": "STOCK",
                "close_price": last_close,
                "change_pct": chg_pct,
                # 歷史逐日個股本益比與月營收 YoY 未於本機回溯保存，留空交由規則中性通過
                "pe_ratio": None,
                "rev_yoy_pct": None,
            }
            continue

        m = etf_live.compute_metrics(ser)
        asset_pairs = [(d, c) for d, c, _v, _t in ser]
        corr_core = etf_live.beta_corr(asset_pairs, core_0050)[1] if (code != "0050" and core_0050) else None
        st = (pit.ds.etf_static or {}).get(code) or {}
        etf_in = {
            "code": code,
            "asset_class": "股票",
            "equity": True,
            "is_leveraged": False,
            "ter": st.get("ter"),
            "tracking_error": st.get("tracking_error"),
            "spread_bps": None,
            "weighted_pe": None,
            "weighted_yoy": None,
            "top10": st.get("top10"),
            "max_single": st.get("max_single"),
            "insti_ratio_pct": None,
        }
        sc = etf_live.score_model(etf_in, m, taiex_m, corr_core)
        ta, tb = etf_live.totals(sc)
        out[code] = {
            "ticker": code,
            "name": pit.ds.names.get(code, code),
            "asset_type": "ETF",
            "close_price": last_close,
            "change_pct": chg_pct,
            "score_a": ta,
            "score_b": tb,
            "dividend_yield_pct": None,
        }
    return out, taiex_m


# ---------------------------------------------------------------------------
# 共用帳本與企業行動（分割／除息）結算核心
# ---------------------------------------------------------------------------
def _max_affordable_odd_shares(ticker, budget, avail_cash, price, fee_cfg):
    """計算在 budget 與 avail_cash 內可買進的最大整數零股數（>= 1）。"""
    px = float(price or 0.0)
    cap = min(float(budget or 0.0), float(avail_cash or 0.0))
    if px <= 0 or cap < px + 1.0:
        return 0
    est = int(cap // px)
    while est > 0:
        gross = round(est * px, 2)
        fee, _ = calc_trade_costs("BUY", ticker, gross, fee_cfg)
        if gross + fee <= cap + 1e-6:
            return est
        est -= 1
    return 0


class _SimLedger:
    """輕量確定性模擬帳本（與 backend/paper_portfolio.py 成本與持倉算術 100% 一致）。"""

    def __init__(self, initial_capital=INITIAL_CAPITAL_TWD, fee_config=None, names=None, tsmc_weights=None):
        self.initial_capital = float(initial_capital)
        self.fee_config = {**DEFAULT_FEE_CONFIG, **(fee_config or {})}
        self.names = dict(DEFAULT_TICKER_NAMES)
        if names:
            self.names.update(names)
        self.tsmc_weights = dict(DEFAULT_TSMC_WEIGHTS)
        if tsmc_weights:
            self.tsmc_weights.update(tsmc_weights)

        self.cash_twd = float(initial_capital)
        self.pending_high_div_cash_twd = 0.0
        self.holdings = {}  # ticker -> dict(shares, avg_cost, last_price, first_buy_date, ...)
        self.total_fees_twd = 0
        self.total_tax_twd = 0
        self.total_dividends_twd = 0.0
        self.realized_pnl_twd = 0.0
        self.processed_dividends = set()
        self.processed_splits = set()
        self.trades = []
        self.daily_records = []

    def apply_splits_for_day(self, trade_date, splits, day_prices):
        """若標的於 trade_date（或首次恢復交易日）發生分割，等比調整持有股數與成本。"""
        applied = []
        for ticker, split_date, ratio in sorted(splits or (), key=lambda x: (x[1], x[0])):
            code = str(ticker).upper()
            sdate = str(split_date)[:10]
            r = float(ratio or 0.0)
            if r <= 0 or (code, sdate) in self.processed_splits:
                continue
            if trade_date < sdate:
                continue
            # 等標的當天有價格（正式恢復交易）才觸發分割調整
            if code not in day_prices or not day_prices[code]:
                continue
            h = self.holdings.get(code)
            if h and h["shares"] > 0:
                old_shares = int(h["shares"])
                new_shares = int(round(old_shares * r))
                h["shares"] = new_shares
                h["avg_cost"] = round(float(h["avg_cost"]) / r, 6)
                h["last_price"] = round(float(day_prices[code]), 4)
                applied.append({"ticker": code, "date": trade_date, "ratio": r, "old_shares": old_shares, "new_shares": new_shares})
            self.processed_splits.add((code, sdate))
        return applied

    def apply_dividends_for_day(self, trade_date, dividends):
        """於除息日（嚴格在今日交易前）結算前一日既有持倉之現金股利。"""
        applied = []
        for ticker, ex_date, cpu in sorted(dividends or (), key=lambda x: (x[1], x[0])):
            code = str(ticker).upper()
            ex_iso = str(ex_date)[:10]
            cash_pu = float(cpu or 0.0)
            if cash_pu <= 0 or ex_iso > trade_date or (code, ex_iso) in self.processed_dividends:
                continue
            h = self.holdings.get(code)
            if h and int(h["shares"]) > 0 and h["first_buy_date"] < ex_iso:
                amt = round(int(h["shares"]) * cash_pu, 2)
                self.cash_twd = round(self.cash_twd + amt, 2)
                self.total_dividends_twd = round(self.total_dividends_twd + amt, 2)
                is_hd = code in HIGH_DIVIDEND_TICKERS
                if is_hd:
                    self.pending_high_div_cash_twd = round(self.pending_high_div_cash_twd + amt, 2)
                applied.append({
                    "ticker": code,
                    "ex_date": ex_iso,
                    "shares": int(h["shares"]),
                    "cash_per_unit": cash_pu,
                    "amount_twd": amt,
                    "is_high_dividend": is_hd,
                })
            self.processed_dividends.add((code, ex_iso))
        return applied

    def execute_order(self, trade_date, action, ticker, shares, exec_price, reason="", tag="rebalance"):
        act = str(action).upper()
        code = str(ticker).upper()
        qty = int(shares)
        px = float(exec_price)
        if qty <= 0 or px <= 0:
            return None
        if act == "BUY":
            blocked, msg = is_excluded_ticker(code, name=self.names.get(code, ""))
            if blocked:
                raise ValueError(f"策略違規買進黑名單標的：{msg}")

        gross = round(qty * px, 2)
        fee, tax = calc_trade_costs(act, code, gross, self.fee_config)

        if act == "BUY":
            total_out = round(gross + fee, 2)
            if total_out > self.cash_twd + 1e-6:
                raise ValueError(f"{trade_date} 買進 {code} {qty} 股需 {total_out} 超過現金 {self.cash_twd}")
            self.cash_twd = round(self.cash_twd - total_out, 2)
            net_cf = -total_out
            h = self.holdings.get(code)
            if h:
                old_s = int(h["shares"])
                new_s = old_s + qty
                h["shares"] = new_s
                h["avg_cost"] = round((float(h["avg_cost"]) * old_s + total_out) / new_s, 6)
                h["last_price"] = round(px, 4)
            else:
                self.holdings[code] = {
                    "ticker": code,
                    "name": self.names.get(code, code),
                    "asset_type": classify_asset_type(code),
                    "shares": qty,
                    "avg_cost": round(total_out / qty, 6),
                    "last_price": round(px, 4),
                    "first_buy_date": trade_date,
                    "market_value_twd": gross,
                    "unrealized_pnl_twd": float(-fee),
                    "unrealized_pnl_pct": round((-fee / total_out) * 100.0, 2) if total_out > 0 else 0.0,
                    "weight_pct": 0.0,
                }
            if code in MARKET_CAP_TICKERS and self.pending_high_div_cash_twd > 0:
                self.pending_high_div_cash_twd = round(max(0.0, self.pending_high_div_cash_twd - total_out), 2)
        elif act == "SELL":
            h = self.holdings.get(code)
            held = int(h["shares"]) if h else 0
            if qty > held:
                raise ValueError(f"{trade_date} 賣出 {code} {qty} 股超過庫存 {held}")
            net_in = round(gross - fee - tax, 2)
            self.cash_twd = round(self.cash_twd + net_in, 2)
            net_cf = net_in
            realized = round(net_in - float(h["avg_cost"]) * qty, 2)
            self.realized_pnl_twd = round(self.realized_pnl_twd + realized, 2)
            rem = held - qty
            if rem == 0:
                del self.holdings[code]
            else:
                h["shares"] = rem
                h["last_price"] = round(px, 4)
        else:
            raise ValueError(f"不支援的委託動作：{act}")

        self.total_fees_twd += fee
        self.total_tax_twd += tax
        rec = {
            "date": trade_date,
            "action": act,
            "ticker": code,
            "shares": qty,
            "price": round(px, 4),
            "gross_amount": gross,
            "fee": fee,
            "tax": tax,
            "net_cash_flow": net_cf,
            "cash_after": self.cash_twd,
            "tag": tag,
            "reason": reason,
        }
        self.trades.append(rec)
        return rec

    def mark_to_market(self, trade_date, day_prices, extra=None):
        mv_total = 0.0
        for code, h in self.holdings.items():
            px = day_prices.get(code)
            if px is not None and px > 0:
                h["last_price"] = round(float(px), 4)
            else:
                px = float(h["last_price"])
            mv = round(int(h["shares"]) * float(px), 2)
            cb = round(int(h["shares"]) * float(h["avg_cost"]), 2)
            pnl = round(mv - cb, 2)
            h["market_value_twd"] = mv
            h["unrealized_pnl_twd"] = pnl
            h["unrealized_pnl_pct"] = round((pnl / cb) * 100.0, 2) if cb > 0 else 0.0
            mv_total += mv

        nav = round(self.cash_twd + mv_total, 2)
        for h in self.holdings.values():
            h["weight_pct"] = round((h["market_value_twd"] / nav) * 100.0, 2) if nav > 0 else 0.0

        cash_pct = round((self.cash_twd / nav) * 100.0, 2) if nav > 0 else 100.0
        tsmc_pct = compute_tsmc_lookthrough_pct(self.holdings, nav, self.tsmc_weights)
        weights = {code: h["weight_pct"] for code, h in self.holdings.items()}
        rec = {
            "date": trade_date,
            "nav": nav,
            "cash_twd": self.cash_twd,
            "cash_pct": cash_pct,
            "market_value_twd": round(mv_total, 2),
            "tsmc_exposure_pct": tsmc_pct,
            "weights": weights,
            "low_cash_buffer": bool(self.holdings) and cash_pct < 10.0,
        }
        if extra:
            rec.update(extra)
        self.daily_records.append(rec)
        return rec


def _day_prices_map(dataset, trade_date):
    out = {}
    for code, pmap in (dataset.prices or {}).items():
        px = pmap.get(trade_date)
        if px is not None and float(px) > 0:
            out[code] = float(px)
    return out


def _select_backtest_dates(dataset, start_date=None, end_date=None):
    dates = dataset.all_trading_dates()
    if start_date:
        dates = [d for d in dates if d >= start_date]
    if end_date:
        dates = [d for d in dates if d <= end_date]
    return dates


# ---------------------------------------------------------------------------
# 績效與風險統計摘要
# ---------------------------------------------------------------------------
def summarize_backtest_result(
    strategy_id,
    strategy_name,
    ledger,
    benchmark_cum_ret_pct=None,
    benchmark_cagr_pct=None,
    tsmc_soft_warning_pct=45.0,
    rf_annual=RF_ANNUAL_DEFAULT,
    extra_meta=None,
):
    recs = ledger.daily_records
    trades = ledger.trades
    cap = ledger.initial_capital
    if not recs:
        return {"strategy_id": strategy_id, "strategy_name": strategy_name, "trading_days": 0}

    start_d = recs[0]["date"]
    end_d = recs[-1]["date"]
    navs = [float(r["nav"]) for r in recs]
    final_nav = navs[-1]
    cum_ret_pct = round((final_nav / cap - 1.0) * 100.0, 2)

    # 年化報酬 CAGR（達 30 日曆天以實際日曆年計算，否則以 252 交易日比例計算）
    try:
        cal_days = (date.fromisoformat(end_d) - date.fromisoformat(start_d)).days
    except ValueError:
        cal_days = 0
    years = (cal_days / 365.25) if cal_days >= 30 else (max(1, len(navs) - 1) / 252.0)
    cagr_pct = round(((final_nav / cap) ** (1.0 / years) - 1.0) * 100.0, 2) if (years > 0 and final_nav > 0) else 0.0

    # MDD
    peak = navs[0]
    peak_date = start_d
    mdd = 0.0
    mdd_peak_date = start_d
    mdd_trough_date = start_d
    for r in recs:
        v = float(r["nav"])
        if v > peak:
            peak = v
            peak_date = r["date"]
        dd = (v / peak - 1.0) if peak > 0 else 0.0
        if dd < mdd:
            mdd = dd
            mdd_peak_date = peak_date
            mdd_trough_date = r["date"]
    mdd_pct = round(mdd * 100.0, 2)

    # 波動度與夏普值（對齊 backend/paper_portfolio._nav_vol_and_sharpe）
    rets = [navs[i] / navs[i - 1] - 1.0 for i in range(1, len(navs)) if navs[i - 1] > 0]
    if len(rets) >= 5:
        sd = statistics.pstdev(rets)
        vol_ann = sd * math.sqrt(252.0)
        mean_ann = statistics.mean(rets) * 252.0
        vol_ann_pct = round(vol_ann * 100.0, 2)
        sharpe = round((mean_ann - rf_annual) / vol_ann, 2) if vol_ann > 0 else None
    else:
        vol_ann_pct = None
        sharpe = None

    # 換手率（單邊定義：(買進總額 + 賣出總額) / 2 ÷ 平均淨值，並年化）
    avg_nav = sum(navs) / len(navs) if navs else cap
    total_gross = sum(float(t["gross_amount"]) for t in trades)
    turnover_total_pct = round((total_gross / 2.0) / avg_nav * 100.0, 2) if avg_nav > 0 else 0.0
    turnover_ann_pct = round(turnover_total_pct / years, 2) if years > 0 else 0.0

    # 不含首日建倉的後續換手率（便於比較純輪動成本）
    post_init_gross = sum(float(t["gross_amount"]) for t in trades if t.get("tag") != "initial_entry")
    post_init_turnover_ann_pct = round(((post_init_gross / 2.0) / avg_nav * 100.0) / years, 2) if (avg_nav > 0 and years > 0) else 0.0

    # 交易成本
    total_cost = ledger.total_fees_twd + ledger.total_tax_twd
    cost_drag_pct = round(total_cost / cap * 100.0, 3)

    # 穿透式 2330 曝險統計
    tsmc_vals = [float(r["tsmc_exposure_pct"]) for r in recs]
    tsmc_min = round(min(tsmc_vals), 2)
    tsmc_avg = round(sum(tsmc_vals) / len(tsmc_vals), 2)
    tsmc_peak = round(max(tsmc_vals), 2)
    tsmc_peak_date = max(recs, key=lambda r: float(r["tsmc_exposure_pct"]))["date"]
    warn_flags = [v >= float(tsmc_soft_warning_pct) for v in tsmc_vals]
    warn_days = sum(1 for f in warn_flags if f)
    warn_episodes = sum(1 for i, f in enumerate(warn_flags) if f and (i == 0 or not warn_flags[i - 1]))

    # 現金水位
    cash_pcts = [float(r["cash_pct"]) for r in recs]
    low_cash_days = sum(1 for r in recs if r.get("low_cash_buffer"))

    alpha_cum = round(cum_ret_pct - benchmark_cum_ret_pct, 2) if benchmark_cum_ret_pct is not None else 0.0
    alpha_cagr = round(cagr_pct - benchmark_cagr_pct, 2) if benchmark_cagr_pct is not None else 0.0

    summary = {
        "strategy_id": strategy_id,
        "strategy_name": strategy_name,
        "start_date": start_d,
        "end_date": end_d,
        "trading_days": len(recs),
        "years": round(years, 3),
        "initial_capital_twd": round(cap, 2),
        "final_nav_twd": round(final_nav, 2),
        "cum_return_pct": cum_ret_pct,
        "cagr_pct": cagr_pct,
        "mdd_pct": mdd_pct,
        "mdd_peak_date": mdd_peak_date,
        "mdd_trough_date": mdd_trough_date,
        "vol_ann_pct": vol_ann_pct,
        "sharpe": sharpe,
        "turnover_total_pct": turnover_total_pct,
        "turnover_ann_pct": turnover_ann_pct,
        "post_init_turnover_ann_pct": post_init_turnover_ann_pct,
        "total_fees_twd": ledger.total_fees_twd,
        "total_tax_twd": ledger.total_tax_twd,
        "total_cost_twd": total_cost,
        "cost_drag_pct": cost_drag_pct,
        "alpha_vs_0050_pct": alpha_cum,
        "cagr_alpha_vs_0050_pct": alpha_cagr,
        "total_dividends_twd": round(ledger.total_dividends_twd, 2),
        "trade_count": len(trades),
        "buy_count": sum(1 for t in trades if t["action"] == "BUY"),
        "sell_count": sum(1 for t in trades if t["action"] == "SELL"),
        "rebalance_days": len({t["date"] for t in trades if t.get("tag") == "rebalance"}),
        "div_reinvest_days": len({t["date"] for t in trades if t.get("tag") == "dividend_reinvest"}),
        "avg_cash_pct": round(sum(cash_pcts) / len(cash_pcts), 2),
        "min_cash_pct": round(min(cash_pcts), 2),
        "max_cash_pct": round(max(cash_pcts), 2),
        "low_cash_buffer_days": low_cash_days,
        "tsmc_exposure_min_pct": tsmc_min,
        "tsmc_exposure_avg_pct": tsmc_avg,
        "tsmc_exposure_peak_pct": tsmc_peak,
        "tsmc_exposure_peak_date": tsmc_peak_date,
        "tsmc_soft_warning_threshold_pct": float(tsmc_soft_warning_pct),
        "tsmc_soft_warning_days": warn_days,
        "tsmc_soft_warning_episodes": warn_episodes,
    }
    if extra_meta:
        summary.update(extra_meta)
    return summary


# ---------------------------------------------------------------------------
# 策略 1：Baseline A（0050 首日 100% 買進持有 + 除息再投入）
# ---------------------------------------------------------------------------
def run_baseline_a(
    dataset,
    start_date=None,
    end_date=None,
    initial_capital=INITIAL_CAPITAL_TWD,
    fee_config=None,
    tsmc_soft_warning_pct=45.0,
):
    dates = _select_backtest_dates(dataset, start_date=start_date, end_date=end_date)
    ledger = _SimLedger(
        initial_capital=initial_capital,
        fee_config=fee_config,
        names=dataset.names,
        tsmc_weights=dataset.tsmc_weights,
    )
    entered = False

    for d in dates:
        day_px = _day_prices_map(dataset, d)
        ledger.apply_splits_for_day(d, dataset.splits, day_px)
        ledger.apply_dividends_for_day(d, dataset.dividends)

        p0050 = day_px.get(BENCHMARK_TICKER)
        if p0050 and p0050 > 0:
            shares = _max_affordable_odd_shares(BENCHMARK_TICKER, ledger.cash_twd, ledger.cash_twd, p0050, ledger.fee_config)
            if shares >= 1:
                tag = "initial_entry" if not entered else "dividend_reinvest"
                rsn = "首日全額買進持有0050" if not entered else "0050除息/零頭現金再投入"
                ledger.execute_order(d, "BUY", BENCHMARK_TICKER, shares, p0050, reason=rsn, tag=tag)
                entered = True

        ledger.mark_to_market(d, day_px)

    summary = summarize_backtest_result(
        "baseline_a",
        "Baseline A｜0050 買進持有含息再投入",
        ledger,
        tsmc_soft_warning_pct=tsmc_soft_warning_pct,
    )
    return {"summary": summary, "daily": ledger.daily_records, "trades": ledger.trades}


# ---------------------------------------------------------------------------
# 策略 2：Baseline B（忠實重現現行 backend/paper_portfolio_rules.py）
# ---------------------------------------------------------------------------
def _snapshot_holdings_for_brief(ledger, pit_prices):
    """以 < d_t 之最新可得價建立現行規則輸入的 holdings 與 totals（嚴格無未來資料）。"""
    out = []
    mv_total = 0.0
    for code, h in ledger.holdings.items():
        px = pit_prices.get(code) or float(h["last_price"])
        mv = round(int(h["shares"]) * float(px), 2)
        cb = round(int(h["shares"]) * float(h["avg_cost"]), 2)
        pnl = round(mv - cb, 2)
        pnl_pct = round((pnl / cb) * 100.0, 2) if cb > 0 else 0.0
        mv_total += mv
        out.append({
            "ticker": code,
            "name": h["name"],
            "shares": int(h["shares"]),
            "avg_cost": float(h["avg_cost"]),
            "last_price": float(px),
            "market_value_twd": mv,
            "unrealized_pnl_twd": pnl,
            "unrealized_pnl_pct": pnl_pct,
            "weight_pct": 0.0,
        })
    nav = round(ledger.cash_twd + mv_total, 2)
    for h in out:
        h["weight_pct"] = round((h["market_value_twd"] / nav) * 100.0, 2) if nav > 0 else 0.0
    return out, nav


def run_baseline_b(
    dataset,
    start_date=None,
    end_date=None,
    initial_capital=INITIAL_CAPITAL_TWD,
    fee_config=None,
    tsmc_soft_warning_pct=45.0,
):
    import paper_portfolio_rules as ppr

    dates = _select_backtest_dates(dataset, start_date=start_date, end_date=end_date)
    pit = _PointInTimeIndex(dataset)
    ledger = _SimLedger(
        initial_capital=initial_capital,
        fee_config=fee_config,
        names=dataset.names,
        tsmc_weights=dataset.tsmc_weights,
    )
    last_trade_date = None

    for d in dates:
        day_px = _day_prices_map(dataset, d)
        ledger.apply_splits_for_day(d, dataset.splits, day_px)
        ledger.apply_dividends_for_day(d, dataset.dividends)

        # 嚴格使用 < d 的資訊計算點時間分數與總經快照
        pit_assets_map, taiex_m = compute_pit_etf_scores(pit, d)
        # 僅保留當日有報價（未停牌）之標的作為可交易候選，價格欄位使用 < d 最新價以維持零未來資料決策
        pit_prices = {c: a["close_price"] for c, a in pit_assets_map.items()}
        # 若為極早期無前一日價格（例如合成測試首日），退回僅知「該標的今日可交易」但不洩漏未來
        tracked_assets = []
        for code in CORE_UNIVERSE:
            if code not in day_px:
                continue
            a = pit_assets_map.get(code)
            if a is not None:
                tracked_assets.append(a)
            else:
                tracked_assets.append({
                    "ticker": code,
                    "name": ledger.names.get(code, code),
                    "asset_type": classify_asset_type(code),
                    "close_price": day_px[code],
                    "change_pct": 0.0,
                    "score_a": 60.0 if classify_asset_type(code) == "ETF" else None,
                    "score_b": 50.0 if classify_asset_type(code) == "ETF" else None,
                    "pe_ratio": None,
                    "rev_yoy_pct": None,
                })

        holdings_brief, est_nav = _snapshot_holdings_for_brief(ledger, pit_prices)
        vix_pts = pit.macro_before("VIXCLS", d, limit=1)
        y10_pts = pit.macro_before("DGS10", d, limit=1)
        usd_pts = pit.macro_before("DTWEXBGS", d, limit=1)
        fed_pts = pit.macro_before("DFEDTARU", d, limit=1)
        macro_hl = []
        if vix_pts:
            macro_hl.append({"metric_code": "INTL_VIX", "value": vix_pts[-1][1]})
        if y10_pts:
            macro_hl.append({"metric_code": "US_10Y_YIELD", "value": y10_pts[-1][1]})
        if usd_pts:
            macro_hl.append({"metric_code": "INTL_USD_BROAD", "value": usd_pts[-1][1]})
        if fed_pts:
            macro_hl.append({"metric_code": "US_FED_RATE_UPPER", "value": fed_pts[-1][1]})

        flows = pit.flows_before(d, limit=1)
        insti_5d = [{"date": flows[-1][0], "foreign_billion": flows[-1][1], "total_billion": flows[-1][1]}] if flows else []
        mkt_idx = {}
        if taiex_m and taiex_m.get("last_close"):
            mkt_idx["發行量加權股價指數"] = {
                "close_index": taiex_m["last_close"],
                "change_pct": taiex_m.get("change_pct"),
            }

        brief = {
            "as_of_date": d,
            "last_trade_date": last_trade_date,
            "portfolio": {
                "cash_twd": ledger.cash_twd,
                "pending_high_div_cash_twd": ledger.pending_high_div_cash_twd,
                "holdings": holdings_brief,
                "totals": {
                    "total_nav_twd": est_nav,
                    "cum_return_pct": round((est_nav / ledger.initial_capital - 1.0) * 100.0, 2),
                    "alpha_vs_0050_pct": 0.0,
                },
                "benchmark_0050": {"nav_twd": ledger.initial_capital, "return_pct": 0.0},
                "fee_config": ledger.fee_config,
            },
            "market_index": mkt_idx,
            "institutional_flows_5d": insti_5d,
            "tracked_assets": tracked_assets,
            "macro_highlights": macro_hl,
            "rebalance_alerts": [],
            "policy": {"v2_config": {"mode": "v1_legacy"}},
        }

        decision = ppr.evaluate_rule_based_decision(brief)
        orders = decision.get("orders") or []
        executed_any = False
        # 先賣後買確保與現行規則一致
        ordered = sorted(orders, key=lambda o: 0 if str(o.get("action")).upper() == "SELL" else 1)
        for od in ordered:
            act = str(od.get("action") or "").upper()
            code = str(od.get("ticker") or "").upper()
            px = day_px.get(code)
            if not px or px <= 0:
                continue
            qty = int(od.get("shares") or 0)
            if act == "SELL":
                held = int((ledger.holdings.get(code) or {}).get("shares") or 0)
                qty = min(qty, held)
                if qty >= 1:
                    ledger.execute_order(d, "SELL", code, qty, px, reason=od.get("reason", ""), tag="rebalance")
                    executed_any = True
            elif act == "BUY":
                # 若當日開收盤跳漲導致原估算股數超過可用現金，自動縮減至最大可買整數股
                max_qty = _max_affordable_odd_shares(code, ledger.cash_twd, ledger.cash_twd, px, ledger.fee_config)
                qty = min(qty, max_qty)
                if qty >= 1:
                    tag = "dividend_reinvest" if "待再投入" in str(od.get("reason") or "") else "rebalance"
                    ledger.execute_order(d, "BUY", code, qty, px, reason=od.get("reason", ""), tag=tag)
                    executed_any = True

        if executed_any:
            last_trade_date = d

        ledger.mark_to_market(d, day_px)

    summary = summarize_backtest_result(
        "baseline_b",
        "Baseline B｜現行規則（40/20/20 + 20%現金底線）",
        ledger,
        tsmc_soft_warning_pct=tsmc_soft_warning_pct,
    )
    return {"summary": summary, "daily": ledger.daily_records, "trades": ledger.trades}


# ---------------------------------------------------------------------------
# 策略 3：Candidate v2（彈性滿倉輪動，不留現金）
# ---------------------------------------------------------------------------
def _category_of_v2(ticker):
    code = str(ticker).upper()
    if code in V2_MARKET_CAP_TICKERS:
        return "market_cap"
    if code in V2_SEMI_CORE_TICKERS:
        return "semi_core"
    if code in V2_HIGH_DIV_TICKERS:
        return "high_div"
    return None


def _ticker_targets_from_category_weights(cat_weights, day_px, policy, regime_score):
    """
    將三大類目標權重展開為標的目標權重（保證總和 = 100%，且僅含當日可交易標的）。
    """
    out = {}

    # 1. 市值型核心
    mc_candidates = [policy.market_cap_primary] + [c for c in V2_MARKET_CAP_TICKERS if c != policy.market_cap_primary]
    mc_pick = next((c for c in mc_candidates if c in day_px), None)
    if mc_pick:
        out[mc_pick] = float(cat_weights["market_cap"])

    # 2. 半導體核心
    sc_candidates = [policy.semi_core_primary] + [c for c in V2_SEMI_CORE_TICKERS if c != policy.semi_core_primary]
    sc_pick = next((c for c in sc_candidates if c in day_px), None)
    if sc_pick:
        out[sc_pick] = float(cat_weights["semi_core"])

    # 3. 高股息防禦（偏空時提高低波 00713 權重，常態依設定比例分配）
    hd_avail = [(c, w) for c, w in policy.high_div_split if c in day_px]
    if not hd_avail:
        fb = next((c for c in V2_HIGH_DIV_TICKERS if c in day_px), None)
        if fb:
            hd_avail = [(fb, 1.0)]
    if hd_avail:
        adj = []
        for c, w in hd_avail:
            bonus = 0.15 if (regime_score < -0.25 and c == policy.defensive_high_div_ticker) else 0.0
            adj.append((c, w + bonus))
        s = sum(w for _c, w in adj)
        for c, w in adj:
            out[c] = float(cat_weights["high_div"]) * (w / s)

    tot = sum(out.values())
    if tot > 0 and abs(tot - 100.0) > 1e-6:
        for k in out:
            out[k] = out[k] / tot * 100.0
    return out


def _estimate_category_weights(ledger, ref_prices):
    """依參考價（< d_t 前收盤價，嚴格無未來資料）估算各類現行權重與總淨值。"""
    cat_mv = {"market_cap": 0.0, "semi_core": 0.0, "high_div": 0.0}
    ticker_mv = {}
    mv_total = 0.0
    for code, h in ledger.holdings.items():
        px = ref_prices.get(code) or float(h["last_price"])
        mv = int(h["shares"]) * float(px)
        ticker_mv[code] = mv
        mv_total += mv
        cat = _category_of_v2(code)
        if cat:
            cat_mv[cat] += mv
    est_nav = ledger.cash_twd + mv_total
    cat_w = {k: (v / est_nav * 100.0 if est_nav > 0 else 0.0) for k, v in cat_mv.items()}
    return cat_w, cat_mv, ticker_mv, est_nav


def evaluate_bear_valve_state(currently_open, regime_score, taiex_closes, vix_val, valve_cfg):
    """
    嚴格無未來資料（僅用 < d_t 序列）判斷 v2.1 熊市現金閥開關與遲滯回補狀態。
    回傳 (new_open: bool, changed: bool, trigger_reason: str, diag: dict)。
    """
    tx = [float(x) for x in (taiex_closes or []) if safe_float(x) and float(x) > 0]
    last_tx = tx[-1] if tx else None
    ma20 = (sum(tx[-20:]) / 20.0) if len(tx) >= 20 else None
    ma60 = (sum(tx[-60:]) / 60.0) if len(tx) >= 60 else None
    bias60_pct = round((last_tx / ma60 - 1.0) * 100.0, 2) if (last_tx and ma60) else None
    above_ma20 = bool(last_tx >= ma20) if (last_tx is not None and ma20 is not None) else False
    above_ma60 = bool(last_tx >= ma60) if (last_tx is not None and ma60 is not None) else False
    vix_num = safe_float(vix_val)

    diag = {
        "taiex_bias60_pct": bias60_pct,
        "vix": round(vix_num, 2) if vix_num is not None else None,
        "taiex_above_ma20": above_ma20,
        "taiex_above_ma60": above_ma60,
    }

    if valve_cfg is None or float(valve_cfg.target_cash_pct) <= 0.0:
        return False, False, "", diag

    reg = float(regime_score)
    if not currently_open:
        reasons = []
        if reg <= float(valve_cfg.open_regime_score):
            reasons.append(f"regime={reg:+.2f}<={valve_cfg.open_regime_score:+.2f}")
        if (
            bias60_pct is not None
            and vix_num is not None
            and bias60_pct <= float(valve_cfg.open_bias60_pct)
            and vix_num >= float(valve_cfg.open_vix)
        ):
            reasons.append(f"bias60={bias60_pct:+.2f}%<={valve_cfg.open_bias60_pct:+.1f}%&VIX={vix_num:.1f}>={valve_cfg.open_vix:.1f}")
        if reasons:
            return True, True, " / ".join(reasons), diag
        return False, False, "", diag

    # 已在熊市現金閥開啟狀態：檢查遲滯止穩關閥條件
    reasons = []
    if reg >= float(valve_cfg.close_regime_score):
        reasons.append(f"regime={reg:+.2f}>={valve_cfg.close_regime_score:+.2f}")
    ma_ready = (ma20 is not None or not valve_cfg.close_require_above_ma20) and (
        ma60 is not None or not valve_cfg.close_require_above_ma60
    )
    ma_ok = (above_ma20 if valve_cfg.close_require_above_ma20 else True) and (
        above_ma60 if valve_cfg.close_require_above_ma60 else True
    )
    if vix_num is not None and vix_num < float(valve_cfg.close_vix) and ma_ready and ma_ok:
        reasons.append(f"VIX={vix_num:.1f}<{valve_cfg.close_vix:.1f}&TAIEX站回MA20/MA60")
    if reasons:
        return False, True, " / ".join(reasons), diag
    return True, False, "", diag


def _split_adjusted_return_between(dataset, ticker, open_date, close_date):
    """計算區間 [open_date, close_date] 之分割還原價格報酬率（%），無法取得時回傳 None。"""
    pmap = (dataset.prices or {}).get(ticker) or {}
    if not pmap:
        return None
    ordered = sorted(pmap.keys())
    idx_o = bisect.bisect_right(ordered, open_date) - 1
    idx_c = bisect.bisect_right(ordered, close_date) - 1
    if idx_o < 0 or idx_c < 0:
        return None
    d_o = ordered[idx_o]
    d_c = ordered[idx_c]
    p_o = float(pmap[d_o])
    p_c = float(pmap[d_c])
    if p_o <= 0 or p_c <= 0:
        return None
    mult = 1.0
    for code, sdate, ratio in (dataset.splits or ()):
        if str(code).upper() == str(ticker).upper() and d_o < str(sdate)[:10] <= d_c and float(ratio) > 0:
            mult *= float(ratio)
    return round(((p_c * mult) / p_o - 1.0) * 100.0, 2)


def _taiex_return_between(dataset, open_date, close_date):
    """計算區間 [open_date, close_date] 加權指數漲跌幅（%）。"""
    tx = dataset.taiex or {}
    if not tx:
        return None
    ordered = sorted(tx.keys())
    idx_o = bisect.bisect_right(ordered, open_date) - 1
    idx_c = bisect.bisect_right(ordered, close_date) - 1
    if idx_o < 0 or idx_c < 0:
        return None
    v_o = float(tx[ordered[idx_o]])
    v_c = float(tx[ordered[idx_c]])
    if v_o <= 0 or v_c <= 0:
        return None
    return round((v_c / v_o - 1.0) * 100.0, 2)


def _deploy_cash_to_targets(ledger, d, day_px, cat_targets, t_targets, ref_prices, deploy_budget, reason_prefix, tag):
    """將 deploy_budget（不超過可用現金）投入欠配分類，並以零股清掃尾數。"""
    budget = min(float(deploy_budget or 0.0), ledger.cash_twd)
    if budget <= 0 or not t_targets:
        return False
    _cur_w, cat_mv, ticker_mv, est_nav = _estimate_category_weights(ledger, ref_prices)
    deficits = {}
    for c in ("market_cap", "semi_core", "high_div"):
        deficits[c] = max(0.0, est_nav * (float(cat_targets.get(c, 0.0)) / 100.0) - cat_mv.get(c, 0.0))
    buyable_cats = [
        c for c in ("market_cap", "semi_core", "high_div")
        if any(code in day_px and _category_of_v2(code) == c for code in t_targets)
    ]
    if not buyable_cats:
        return False

    pos_def = {c: deficits[c] for c in buyable_cats if deficits[c] > 1.0}
    if pos_def:
        tot_def = sum(pos_def.values())
        cat_allocs = [(c, budget * (pos_def[c] / tot_def)) for c in sorted(pos_def, key=lambda k: pos_def[k], reverse=True)]
    else:
        tot_w = sum(float(cat_targets.get(c, 0.0)) for c in buyable_cats)
        cat_allocs = [
            (c, budget * (float(cat_targets.get(c, 0.0)) / tot_w) if tot_w > 0 else budget / len(buyable_cats))
            for c in sorted(buyable_cats, key=lambda k: float(cat_targets.get(k, 0.0)), reverse=True)
        ]

    bought_any = False
    rem_budget = budget
    for cat, cat_b in cat_allocs:
        alloc = min(cat_b, rem_budget, ledger.cash_twd)
        if alloc < 100.0:
            continue
        cands = [code for code in t_targets if _category_of_v2(code) == cat and code in day_px]
        if not cands:
            continue
        # 類內依各標的欠配金額分配（如 00713 / 0056 雙檔高股息）
        sub_gaps = []
        for code in cands:
            g = max(0.0, est_nav * (float(t_targets.get(code, 0.0)) / 100.0) - ticker_mv.get(code, 0.0))
            sub_gaps.append((g, float(t_targets.get(code, 0.0)), code))
        pos_sub = [x for x in sub_gaps if x[0] > 1.0]
        if len(pos_sub) >= 2 and alloc >= 10_000.0:
            sg_sum = sum(x[0] for x in pos_sub)
            picks = [(code, alloc * (g / sg_sum)) for g, _w, code in sorted(pos_sub, reverse=True)]
        else:
            sub_gaps.sort(reverse=True)
            picks = [(sub_gaps[0][2], alloc)]
        for pick, p_budget in picks:
            px = day_px[pick]
            qty = _max_affordable_odd_shares(pick, min(p_budget, rem_budget), ledger.cash_twd, px, ledger.fee_config)
            if qty >= 1:
                rec = ledger.execute_order(
                    d, "BUY", pick, qty, px,
                    reason=f"{reason_prefix}買進{cat}({pick})",
                    tag=tag,
                )
                rem_budget = max(0.0, rem_budget - (rec["gross_amount"] + rec["fee"]))
                bought_any = True

    # 尾數清掃（僅限 deploy_budget 內）
    for _ in range(4):
        if rem_budget < 50.0 or ledger.cash_twd < 50.0:
            break
        cur_w, _cmv, _tmv, _nv = _estimate_category_weights(ledger, day_px)
        rem_gaps = sorted(
            [(float(cat_targets.get(c, 0.0)) - cur_w.get(c, 0.0), c) for c in buyable_cats],
            reverse=True,
        )
        swept = False
        for _g, cat in rem_gaps:
            cands = [code for code in t_targets if _category_of_v2(code) == cat and code in day_px]
            if not cands:
                continue
            pick = cands[0]
            px = day_px[pick]
            qty = _max_affordable_odd_shares(pick, rem_budget, ledger.cash_twd, px, ledger.fee_config)
            if qty >= 1:
                rec = ledger.execute_order(
                    d, "BUY", pick, qty, px,
                    reason=f"{reason_prefix}零頭清掃補買{cat}({pick})",
                    tag=tag,
                )
                rem_budget = max(0.0, rem_budget - (rec["gross_amount"] + rec["fee"]))
                bought_any = True
                swept = True
                break
        if not swept:
            break
    return bought_any


def _raise_cash_for_bear_valve(ledger, d, day_px, eff_cat_targets, t_targets, ref_prices, target_cash_twd, pol, trigger_reason):
    """
    熊市現金閥開啟時籌措真現金至 target_cash_twd：
    1. 優先賣出高於縮放後目標權重的超配分類，順位為成長部位優先（semi_core -> market_cap -> high_div）；
    2. 若因部分分類原本欠配或停牌仍不足目標現金水位，則依同順位自剩餘可交易持倉補賣至目標水位。
    """
    _cur_w, cat_mv, ticker_mv, est_nav = _estimate_category_weights(ledger, ref_prices)
    cash_need = max(0.0, float(target_cash_twd) - ledger.cash_twd)
    if cash_need < pol.min_leg_amount_twd:
        return False

    priority_cats = ("semi_core", "market_cap", "high_div")
    sold_any = False
    fee_tax_gross_up = 1.0022  # 預留約 0.22% 手續費＋ETF 證交稅以貼近目標淨現金

    # Pass 1：優先減碼相對於縮放後目標之超配部位（成長部位優先）
    for cat in priority_cats:
        rem_need = max(0.0, float(target_cash_twd) - ledger.cash_twd)
        if rem_need < pol.min_leg_amount_twd:
            break
        scaled_t_mv = est_nav * (float(eff_cat_targets.get(cat, 0.0)) / 100.0)
        excess = max(0.0, cat_mv.get(cat, 0.0) - scaled_t_mv)
        sell_target = min(excess, rem_need * fee_tax_gross_up)
        if sell_target < pol.min_leg_amount_twd:
            continue
        cat_holdings = [c for c in ledger.holdings if _category_of_v2(c) == cat and c in day_px]
        cat_holdings.sort(
            key=lambda c: ticker_mv.get(c, 0.0) - est_nav * (float(t_targets.get(c, 0.0)) / 100.0),
            reverse=True,
        )
        rem_cat_sell = sell_target
        for code in cat_holdings:
            if rem_cat_sell < pol.min_leg_amount_twd:
                break
            px = day_px[code]
            held = int(ledger.holdings[code]["shares"])
            qty = min(held, int(rem_cat_sell // px))
            if qty >= 1:
                rec = ledger.execute_order(
                    d, "SELL", code, qty, px,
                    reason=f"v2.1熊市現金閥開閥({trigger_reason})優先減碼超配{cat}",
                    tag="bear_valve_open",
                )
                rem_cat_sell -= rec["gross_amount"]
                sold_any = True

    # Pass 2：若仍低於目標現金水位，依成長優先順位等比或依序補足剩餘現金缺口
    rem_need = max(0.0, float(target_cash_twd) - ledger.cash_twd)
    if rem_need >= pol.min_leg_amount_twd:
        for cat in priority_cats:
            rem_need = max(0.0, float(target_cash_twd) - ledger.cash_twd)
            if rem_need < pol.min_leg_amount_twd:
                break
            cat_holdings = [c for c in ledger.holdings if _category_of_v2(c) == cat and c in day_px]
            cat_holdings.sort(key=lambda c: int(ledger.holdings[c]["shares"]) * day_px[c], reverse=True)
            for code in cat_holdings:
                rem_need = max(0.0, float(target_cash_twd) - ledger.cash_twd)
                if rem_need < pol.min_leg_amount_twd:
                    break
                px = day_px[code]
                held = int(ledger.holdings[code]["shares"])
                qty = min(held, int((rem_need * fee_tax_gross_up) // px))
                if qty >= 1:
                    ledger.execute_order(
                        d, "SELL", code, qty, px,
                        reason=f"v2.1熊市現金閥開閥補齊目標現金({cat})",
                        tag="bear_valve_open",
                    )
                    sold_any = True
    return sold_any


def run_candidate_v2(
    dataset,
    policy=None,
    start_date=None,
    end_date=None,
    initial_capital=INITIAL_CAPITAL_TWD,
    fee_config=None,
):
    pol = policy or V2PolicyConfig()
    bands = pol.resolved_bands()
    valve_cfg = pol.bear_cash_valve if (pol.bear_cash_valve and float(pol.bear_cash_valve.target_cash_pct) > 0.0) else None
    dates = _select_backtest_dates(dataset, start_date=start_date, end_date=end_date)
    pit = _PointInTimeIndex(dataset)
    ledger = _SimLedger(
        initial_capital=initial_capital,
        fee_config=fee_config,
        names=dataset.names,
        tsmc_weights=dataset.tsmc_weights,
    )

    last_rebal_idx = -10_000
    entered = False
    valve_open = False
    valve_events = []
    active_episode = None

    for idx, d in enumerate(dates):
        day_px = _day_prices_map(dataset, d)
        ledger.apply_splits_for_day(d, dataset.splits, day_px)
        ledger.apply_dividends_for_day(d, dataset.dividends)

        # 1. 嚴格無未來資料計算當日目標權重與熊市現金閥狀態（僅用 < d 資料）
        sig = compute_regime_signal(pit, d, policy=pol, include_foreign_flow=pol.include_foreign_flow)
        cat_targets = compute_dynamic_target_weights(sig["regime_score"], sig["semi_tilt"], bands)

        valve_changed = False
        valve_trigger = ""
        valve_diag = None
        if valve_cfg is not None:
            tx_before = [c for _dt, c in pit.taiex_before(d, limit=80)]
            vix_pts = pit.macro_before("VIXCLS", d, limit=1)
            vix_val = vix_pts[-1][1] if vix_pts else None
            new_open, valve_changed, valve_trigger, valve_diag = evaluate_bear_valve_state(
                valve_open, sig["regime_score"], tx_before, vix_val, valve_cfg
            )
            valve_open = new_open
            if valve_changed and valve_open:
                active_episode = {
                    "episode": len(valve_events) + 1,
                    "open_date": d,
                    "open_idx": idx,
                    "open_trigger": valve_trigger,
                    "open_regime_score": sig["regime_score"],
                    "open_bias60_pct": valve_diag["taiex_bias60_pct"],
                    "open_vix": valve_diag["vix"],
                    "close_date": None,
                    "close_idx": None,
                    "close_trigger": None,
                    "close_regime_score": None,
                    "close_bias60_pct": None,
                    "close_vix": None,
                    "holding_trading_days": 0,
                }
                valve_events.append(active_episode)
            elif valve_changed and (not valve_open) and active_episode is not None:
                active_episode["close_date"] = d
                active_episode["close_idx"] = idx
                active_episode["close_trigger"] = valve_trigger
                active_episode["close_regime_score"] = sig["regime_score"]
                active_episode["close_bias60_pct"] = valve_diag["taiex_bias60_pct"]
                active_episode["close_vix"] = valve_diag["vix"]
                active_episode["holding_trading_days"] = idx - active_episode["open_idx"]
                active_episode = None

        cur_target_cash_pct = float(valve_cfg.target_cash_pct) if (valve_cfg is not None and valve_open) else 0.0
        equity_scale = (100.0 - cur_target_cash_pct) / 100.0
        eff_cat_targets = {c: round(float(w) * equity_scale, 4) for c, w in cat_targets.items()}

        # 參考前收盤價（嚴格 < d）供訊號與偏離判定；若某標的尚無前收盤則用持倉 last_price
        ref_prices = {}
        for code in set(list(ledger.holdings.keys()) + list(V2_MARKET_CAP_TICKERS) + list(V2_SEMI_CORE_TICKERS) + list(V2_HIGH_DIV_TICKERS)):
            ser = pit.split_adjusted_closes_before(code, d, limit=1)
            if ser:
                ref_prices[code] = ser[-1][1]

        rebalanced_today = False

        # 2. 首日建倉（一般為 100% 滿倉；若首日現金閥已開啟則保留 target_cash_pct 現金）
        if not entered:
            t_targets = _ticker_targets_from_category_weights(cat_targets, day_px, pol, sig["regime_score"])
            if t_targets:
                base_cap = ledger.cash_twd * equity_scale
                ordered_t = sorted(t_targets.items(), key=lambda x: x[1], reverse=True)
                for code, tw in ordered_t:
                    px = day_px.get(code)
                    if not px:
                        continue
                    budget = base_cap * (tw / 100.0)
                    qty = _max_affordable_odd_shares(code, budget, ledger.cash_twd, px, ledger.fee_config)
                    if qty >= 1:
                        ledger.execute_order(
                            d, "BUY", code, qty, px,
                            reason=f"v2首日滿倉建倉(目標{tw * equity_scale:.1f}%｜訊號{sig['regime_score']:+.2f})",
                            tag="initial_entry",
                        )
                # 尾數清掃：僅動用超過目標現金水位之餘額
                target_cash_init = ledger.initial_capital * (cur_target_cash_pct / 100.0)
                for _ in range(4):
                    if not ledger.holdings:
                        break
                    avail_sweep = max(0.0, ledger.cash_twd - target_cash_init)
                    if avail_sweep < 50.0:
                        break
                    cur_w, _cmv, _tmv, _nav_now = _estimate_category_weights(ledger, day_px)
                    deficits = sorted(
                        [(eff_cat_targets[cat] - cur_w[cat], cat) for cat in ("market_cap", "semi_core", "high_div")],
                        reverse=True,
                    )
                    bought_more = False
                    for _gap, cat in deficits:
                        cands = [c for c in t_targets if _category_of_v2(c) == cat and c in day_px]
                        if not cands:
                            continue
                        pick = cands[0]
                        qty = _max_affordable_odd_shares(pick, avail_sweep, ledger.cash_twd, day_px[pick], ledger.fee_config)
                        if qty >= 1:
                            ledger.execute_order(d, "BUY", pick, qty, day_px[pick], reason="v2首日零頭清掃滿倉", tag="initial_entry")
                            bought_more = True
                            break
                    if not bought_more:
                        break
                if ledger.holdings:
                    entered = True
                    last_rebal_idx = idx
                    rebalanced_today = True

        # 2.5 熊市現金閥開關事件（即時執行，不受 30 日常規換倉冷卻限制）
        if entered and (not rebalanced_today) and valve_cfg is not None and valve_changed:
            _cur_w, _cmv, _tmv, est_nav = _estimate_category_weights(ledger, ref_prices)
            t_targets_eq = _ticker_targets_from_category_weights(cat_targets, day_px, pol, sig["regime_score"])
            if valve_open:
                target_cash_twd = est_nav * (cur_target_cash_pct / 100.0)
                t_targets_scaled = {c: w * equity_scale for c, w in t_targets_eq.items()}
                sold_valve = _raise_cash_for_bear_valve(
                    ledger, d, day_px, eff_cat_targets, t_targets_scaled, ref_prices,
                    target_cash_twd, pol, valve_trigger,
                )
                if sold_valve:
                    last_rebal_idx = idx
                    rebalanced_today = True
            else:
                # 關閥回補：免冷卻期立即將可用現金全數投入至 100% 目標配置
                bought_valve = _deploy_cash_to_targets(
                    ledger, d, day_px, cat_targets, t_targets_eq, ref_prices,
                    ledger.cash_twd, f"v2.1熊市現金閥關閥止穩回補({valve_trigger})，",
                    tag="bear_valve_close",
                )
                if bought_valve:
                    last_rebal_idx = idx
                    rebalanced_today = True

        # 3. 後續交易日：冷卻期滿且達偏離與最低換倉金額門檻 → 同日一賣一買零現金換股
        if entered and not rebalanced_today:
            # 用 < d 價格估算現行權重（零未來資料觸發判定）
            cur_cat_w, cat_mv, ticker_mv, est_nav = _estimate_category_weights(ledger, ref_prices)
            target_cash_twd = est_nav * (cur_target_cash_pct / 100.0)
            cat_drift = {c: eff_cat_targets[c] - cur_cat_w[c] for c in ("market_cap", "semi_core", "high_div")}
            max_drift = max(abs(v) for v in cat_drift.values())
            sell_need_twd = sum(max(0.0, (-cat_drift[c] / 100.0) * est_nav) for c in cat_drift)
            buy_need_twd = sum(max(0.0, (cat_drift[c] / 100.0) * est_nav) for c in cat_drift)
            planned_swap_twd = min(sell_need_twd, buy_need_twd)

            cooldown_ok = (idx - last_rebal_idx) >= int(pol.cooldown_trading_days)
            if (
                cooldown_ok
                and max_drift >= float(pol.min_drift_pct)
                and planned_swap_twd >= float(pol.min_trade_amount_twd)
            ):
                # 確認超配與欠配類別當日皆有未停牌標的可以換股
                over_cats = [c for c, dv in cat_drift.items() if (-dv / 100.0) * est_nav >= pol.min_leg_amount_twd]
                under_cats = [c for c, dv in cat_drift.items() if (dv / 100.0) * est_nav >= pol.min_leg_amount_twd]

                sellable_over = [
                    c for c in over_cats
                    if any(code in day_px and _category_of_v2(code) == c for code in ledger.holdings)
                ]
                t_targets_eq = _ticker_targets_from_category_weights(cat_targets, day_px, pol, sig["regime_score"])
                t_targets = {c: w * equity_scale for c, w in t_targets_eq.items()}
                buyable_under = [
                    c for c in under_cats
                    if any(code in day_px and _category_of_v2(code) == c for code in t_targets)
                ]

                if sellable_over and buyable_under:
                    # Step 3a: 先賣超配類別（以當日執行價換算股數）
                    sold_any = False
                    for cat in sellable_over:
                        excess_twd = (-cat_drift[cat] / 100.0) * est_nav
                        # 類內依持倉偏離大到小賣出
                        cat_holdings = [
                            code for code in ledger.holdings
                            if _category_of_v2(code) == cat and code in day_px
                        ]
                        cat_holdings.sort(
                            key=lambda c: ticker_mv.get(c, 0.0) - est_nav * (t_targets.get(c, 0.0) / 100.0),
                            reverse=True,
                        )
                        rem_sell = excess_twd
                        for code in cat_holdings:
                            if rem_sell < pol.min_leg_amount_twd:
                                break
                            px = day_px[code]
                            held = int(ledger.holdings[code]["shares"])
                            qty = min(held, int(rem_sell // px))
                            if qty >= 1:
                                rec = ledger.execute_order(
                                    d, "SELL", code, qty, px,
                                    reason=f"v2零現金換股賣超配{cat}(現{cur_cat_w[cat]:.1f}%->目標{eff_cat_targets[cat]:.1f}%｜訊號{sig['regime_score']:+.2f})",
                                    tag="rebalance",
                                )
                                rem_sell -= rec["gross_amount"]
                                sold_any = True

                    # Step 3b: 同日立即將超過目標現金水位之賣出淨所得全數買進欠配類別
                    avail_for_buy = max(0.0, ledger.cash_twd - target_cash_twd)
                    if sold_any and avail_for_buy > 0:
                        rem_buy_budget = avail_for_buy
                        total_under_gap = sum((cat_drift[c] / 100.0) * est_nav for c in buyable_under)
                        for cat in sorted(buyable_under, key=lambda c: cat_drift[c], reverse=True):
                            share_ratio = ((cat_drift[cat] / 100.0) * est_nav / total_under_gap) if total_under_gap > 0 else (1.0 / len(buyable_under))
                            cat_budget = min(avail_for_buy * share_ratio, rem_buy_budget, ledger.cash_twd)
                            cands = [code for code in t_targets if _category_of_v2(code) == cat and code in day_px]
                            # 類內挑最欠配標的買進
                            cands.sort(
                                key=lambda c: est_nav * (t_targets.get(c, 0.0) / 100.0) - ticker_mv.get(c, 0.0),
                                reverse=True,
                            )
                            if not cands:
                                continue
                            pick = cands[0]
                            px = day_px[pick]
                            qty = _max_affordable_odd_shares(pick, cat_budget, ledger.cash_twd, px, ledger.fee_config)
                            if qty >= 1:
                                rec = ledger.execute_order(
                                    d, "BUY", pick, qty, px,
                                    reason=f"v2同日零現金換股買欠配{cat}(現{cur_cat_w[cat]:.1f}%->目標{eff_cat_targets[cat]:.1f}%)",
                                    tag="rebalance",
                                )
                                rem_buy_budget = max(0.0, rem_buy_budget - (rec["gross_amount"] + rec["fee"]))

                        # 掃淨換股後零頭現金買進最欠配標的（仍保留目標熊市現金）
                        top_under = max(buyable_under, key=lambda c: cat_drift[c])
                        cands = [code for code in t_targets if _category_of_v2(code) == top_under and code in day_px]
                        sweep_cap = max(0.0, ledger.cash_twd - target_cash_twd)
                        if cands and sweep_cap > 0:
                            pick = cands[0]
                            qty = _max_affordable_odd_shares(pick, sweep_cap, ledger.cash_twd, day_px[pick], ledger.fee_config)
                            if qty >= 1:
                                ledger.execute_order(
                                    d, "BUY", pick, qty, day_px[pick],
                                    reason=f"v2換股零頭清掃補買{top_under}",
                                    tag="rebalance",
                                )

                        last_rebal_idx = idx
                        rebalanced_today = True

            # 4. 股息／零頭達門檻即以盤中零股再投入最欠配類別（不受再平衡冷卻期限制；開閥時僅投入超出目標現金之餘額）
            deployable_div_cash = max(0.0, ledger.cash_twd - target_cash_twd)
            if (not rebalanced_today) and deployable_div_cash >= float(pol.dividend_reinvest_threshold_twd):
                t_targets_eq = _ticker_targets_from_category_weights(cat_targets, day_px, pol, sig["regime_score"])
                t_targets = {c: w * equity_scale for c, w in t_targets_eq.items()}
                # 按類別缺口排序找最欠配且可交易的標的
                for _cat_gap, cat in sorted(((cat_drift[c], c) for c in cat_drift), reverse=True):
                    cands = [code for code in t_targets if _category_of_v2(code) == cat and code in day_px]
                    if not cands:
                        continue
                    cands.sort(
                        key=lambda c: est_nav * (t_targets.get(c, 0.0) / 100.0) - ticker_mv.get(c, 0.0),
                        reverse=True,
                    )
                    pick = cands[0]
                    px = day_px[pick]
                    qty = _max_affordable_odd_shares(pick, deployable_div_cash, ledger.cash_twd, px, ledger.fee_config)
                    if qty >= 1:
                        ledger.execute_order(
                            d, "BUY", pick, qty, px,
                            reason=f"v2股息/零頭達NT${pol.dividend_reinvest_threshold_twd:,.0f}零股再投入最欠配{cat}({pick})",
                            tag="dividend_reinvest",
                        )
                        break

        extra_rec = {
            "regime_score": sig["regime_score"],
            "semi_tilt": sig["semi_tilt"],
            "target_weights": eff_cat_targets if valve_cfg is not None else cat_targets,
        }
        if valve_cfg is not None:
            extra_rec.update({
                "valve_open": valve_open,
                "target_cash_pct": cur_target_cash_pct,
                "taiex_bias60_pct": valve_diag["taiex_bias60_pct"],
                "vix": valve_diag["vix"],
                "taiex_above_ma20": valve_diag["taiex_above_ma20"],
                "taiex_above_ma60": valve_diag["taiex_above_ma60"],
            })
        ledger.mark_to_market(d, day_px, extra=extra_rec)

    # 若回測結束時現金閥仍處於開啟狀態，結算其停留日數與區間漲跌幅
    if active_episode is not None and dates:
        active_episode["holding_trading_days"] = (len(dates) - 1) - active_episode["open_idx"]
        active_episode["close_trigger"] = "end_of_backtest(未關閥)"

    daily_by_date = {r["date"]: r for r in ledger.daily_records}
    for ep in valve_events:
        o_d = ep["open_date"]
        c_d = ep["close_date"] or (dates[-1] if dates else o_d)
        ep["eval_end_date"] = c_d
        ep["taiex_return_pct"] = _taiex_return_between(dataset, o_d, c_d)
        ep["bench_0050_price_return_pct"] = _split_adjusted_return_between(dataset, BENCHMARK_TICKER, o_d, c_d)
        o_nav = daily_by_date.get(o_d, {}).get("nav")
        c_nav = daily_by_date.get(c_d, {}).get("nav")
        ep["portfolio_return_pct"] = round((c_nav / o_nav - 1.0) * 100.0, 2) if (o_nav and c_nav) else None
        tx_ret = ep["taiex_return_pct"]
        if tx_ret is None:
            ep["verdict"] = "無大盤資料"
        elif tx_ret <= -1.0:
            ep["verdict"] = "避開下跌"
        elif tx_ret >= 1.0:
            ep["verdict"] = "賣低買高/洗盤"
        else:
            ep["verdict"] = "橫盤震盪"

    valve_meta = {}
    if valve_cfg is not None:
        v_open_days = sum(1 for r in ledger.daily_records if r.get("valve_open"))
        valve_meta = {
            "bear_cash_valve": {
                "target_cash_pct": float(valve_cfg.target_cash_pct),
                "label": valve_cfg.label,
                "open_regime_score": float(valve_cfg.open_regime_score),
                "open_bias60_pct": float(valve_cfg.open_bias60_pct),
                "open_vix": float(valve_cfg.open_vix),
                "close_regime_score": float(valve_cfg.close_regime_score),
                "close_vix": float(valve_cfg.close_vix),
            },
            "valve_trigger_count": len(valve_events),
            "valve_open_days": v_open_days,
            "valve_open_pct_of_days": round(v_open_days / len(ledger.daily_records) * 100.0, 2) if ledger.daily_records else 0.0,
        }

    strat_id = f"candidate_v2_1_cash{int(round(valve_cfg.target_cash_pct))}" if valve_cfg is not None else "candidate_v2"
    if valve_cfg is not None:
        strat_name = (
            f"Candidate v2.1｜熊市現金閥({int(round(valve_cfg.target_cash_pct))}%現金/"
            f"{pol.band_profile}/CD{pol.cooldown_trading_days}/Min{int(pol.min_trade_amount_twd/1000)}k)"
        )
    else:
        strat_name = f"Candidate v2｜彈性滿倉輪動({pol.band_profile}/CD{pol.cooldown_trading_days}/Min{int(pol.min_trade_amount_twd/1000)}k)"

    summary = summarize_backtest_result(
        strat_id,
        strat_name,
        ledger,
        tsmc_soft_warning_pct=pol.tsmc_soft_warning_pct,
        extra_meta={
            "policy": {
                "band_profile": pol.band_profile,
                "cooldown_trading_days": pol.cooldown_trading_days,
                "min_trade_amount_twd": pol.min_trade_amount_twd,
                "min_drift_pct": pol.min_drift_pct,
                "dividend_reinvest_threshold_twd": pol.dividend_reinvest_threshold_twd,
                "tsmc_soft_warning_pct": pol.tsmc_soft_warning_pct,
            },
            **valve_meta,
        },
    )
    out = {"summary": summary, "daily": ledger.daily_records, "trades": ledger.trades}
    if valve_cfg is not None:
        out["valve_events"] = valve_events
    return out


# ---------------------------------------------------------------------------
# 同場比較與敏感度分析套件
# ---------------------------------------------------------------------------
def run_comparison(
    dataset,
    v2_policy=None,
    start_date=None,
    end_date=None,
    initial_capital=INITIAL_CAPITAL_TWD,
    fee_config=None,
):
    pol = v2_policy or V2PolicyConfig()
    res_a = run_baseline_a(
        dataset, start_date=start_date, end_date=end_date,
        initial_capital=initial_capital, fee_config=fee_config,
        tsmc_soft_warning_pct=pol.tsmc_soft_warning_pct,
    )
    b_cum = res_a["summary"].get("cum_return_pct", 0.0)
    b_cagr = res_a["summary"].get("cagr_pct", 0.0)

    res_b = run_baseline_b(
        dataset, start_date=start_date, end_date=end_date,
        initial_capital=initial_capital, fee_config=fee_config,
        tsmc_soft_warning_pct=pol.tsmc_soft_warning_pct,
    )
    res_b["summary"]["alpha_vs_0050_pct"] = round(res_b["summary"]["cum_return_pct"] - b_cum, 2)
    res_b["summary"]["cagr_alpha_vs_0050_pct"] = round(res_b["summary"]["cagr_pct"] - b_cagr, 2)

    res_v2 = run_candidate_v2(
        dataset, policy=pol, start_date=start_date, end_date=end_date,
        initial_capital=initial_capital, fee_config=fee_config,
    )
    res_v2["summary"]["alpha_vs_0050_pct"] = round(res_v2["summary"]["cum_return_pct"] - b_cum, 2)
    res_v2["summary"]["cagr_alpha_vs_0050_pct"] = round(res_v2["summary"]["cagr_pct"] - b_cagr, 2)

    return {
        "baseline_a": res_a,
        "baseline_b": res_b,
        "candidate_v2": res_v2,
    }


def run_sensitivity_suite(
    dataset,
    base_policy=None,
    start_date=None,
    end_date=None,
    initial_capital=INITIAL_CAPITAL_TWD,
    fee_config=None,
):
    """針對四大核心參數維度（冷卻期、換倉門檻、股息再投入門檻、彈性區間寬度）執行單因子敏感度掃描。"""
    base = base_policy or V2PolicyConfig()
    ref_a = run_baseline_a(
        dataset, start_date=start_date, end_date=end_date,
        initial_capital=initial_capital, fee_config=fee_config,
        tsmc_soft_warning_pct=base.tsmc_soft_warning_pct,
    )
    b_cum = ref_a["summary"]["cum_return_pct"]
    b_cagr = ref_a["summary"]["cagr_pct"]

    def _eval(label, **overrides):
        cfg = copy.copy(base)
        for k, v in overrides.items():
            setattr(cfg, k, v)
        res = run_candidate_v2(
            dataset, policy=cfg, start_date=start_date, end_date=end_date,
            initial_capital=initial_capital, fee_config=fee_config,
        )
        s = res["summary"]
        s["alpha_vs_0050_pct"] = round(s["cum_return_pct"] - b_cum, 2)
        s["cagr_alpha_vs_0050_pct"] = round(s["cagr_pct"] - b_cagr, 2)
        s["label"] = label
        return s

    return {
        "benchmark_0050": ref_a["summary"],
        "cooldown_days": [
            _eval(f"{cd} 交易日", cooldown_trading_days=cd)
            for cd in (5, 10, 20, 40)
        ],
        "rebalance_threshold": [
            _eval(f"NT${amt // 1000}k / 偏離{drift:.0f}%", min_trade_amount_twd=float(amt), min_drift_pct=float(drift))
            for amt, drift in ((20_000, 3.0), (50_000, 5.0), (80_000, 8.0))
        ],
        "dividend_reinvest_threshold": [
            _eval(f"NT${amt:,}", dividend_reinvest_threshold_twd=float(amt))
            for amt in (2_000, 3_000, 5_000, 10_000)
        ],
        "band_width": [
            _eval(lbl, band_profile=prof)
            for prof, lbl in (("narrow", "窄區間 (40-55 / 15-30 / 22.5-37.5)"),
                              ("standard", "標準區間 (30-65 / 10-40 / 15-45)"),
                              ("wide", "寬區間 (25-70 / 5-45 / 10-55)"))
        ],
    }


# ---------------------------------------------------------------------------
# 5 年分段拆解、官方快取合併與 v2.1 熊市現金閥壓力測試套件
# ---------------------------------------------------------------------------
def compute_segmented_metrics(daily_records, segments=DEFAULT_5Y_SEGMENTS, initial_capital=INITIAL_CAPITAL_TWD):
    """
    依指定區段 [(seg_id, label, start_iso, end_iso), ...] 計算各段報酬率、MDD 與平均現金水位。
    區段基準淨值採該區段起始日前一交易日收盤淨值（首段採 initial_capital），
    確保相鄰區段報酬率連乘等於全期累積報酬，且不遺漏區段首日跳空報酬。
    """
    recs = sorted(daily_records or [], key=lambda r: r["date"])
    out = []
    for seg_id, label, seg_start, seg_end in (segments or ()):
        sub = [r for r in recs if seg_start <= r["date"] <= seg_end]
        if not sub:
            out.append({
                "segment_id": seg_id,
                "label": label,
                "start_date": seg_start,
                "end_date": seg_end,
                "trading_days": 0,
                "start_nav_twd": None,
                "end_nav_twd": None,
                "return_pct": None,
                "mdd_pct": None,
                "mdd_peak_date": None,
                "mdd_trough_date": None,
                "avg_cash_pct": None,
                "valve_open_days": 0,
            })
            continue

        prev_recs = [r for r in recs if r["date"] < seg_start]
        base_nav = float(prev_recs[-1]["nav"]) if prev_recs else float(initial_capital)
        base_date = prev_recs[-1]["date"] if prev_recs else sub[0]["date"]
        end_nav = float(sub[-1]["nav"])
        ret_pct = round((end_nav / base_nav - 1.0) * 100.0, 2) if base_nav > 0 else 0.0

        peak = base_nav
        peak_date = base_date
        mdd = 0.0
        mdd_peak_date = base_date
        mdd_trough_date = sub[0]["date"]
        for r in sub:
            v = float(r["nav"])
            if v > peak:
                peak = v
                peak_date = r["date"]
            dd = (v / peak - 1.0) if peak > 0 else 0.0
            if dd < mdd:
                mdd = dd
                mdd_peak_date = peak_date
                mdd_trough_date = r["date"]

        cash_vals = [float(r.get("cash_pct", 0.0)) for r in sub]
        out.append({
            "segment_id": seg_id,
            "label": label,
            "start_date": sub[0]["date"],
            "end_date": sub[-1]["date"],
            "trading_days": len(sub),
            "start_nav_twd": round(base_nav, 2),
            "end_nav_twd": round(end_nav, 2),
            "return_pct": ret_pct,
            "mdd_pct": round(mdd * 100.0, 2),
            "mdd_peak_date": mdd_peak_date,
            "mdd_trough_date": mdd_trough_date,
            "avg_cash_pct": round(sum(cash_vals) / len(cash_vals), 2) if cash_vals else 0.0,
            "valve_open_days": sum(1 for r in sub if r.get("valve_open")),
        })
    return out


def merge_official_caches(cache_paths, output_path=None):
    """
    合併多份官方歷史快取 JSON（如 2021-10..2023-09 與 2023-10..2026-12），
    執行去重與按日期排序（較晚路徑覆蓋同日重複資料），選擇性原子寫入 output_path。
    """
    prices = {}
    taiex = {}
    div_map = {}
    fred = {}
    foreign_flows = {}
    failures = []
    sources = []

    for path in cache_paths:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        sources.append(os.path.basename(path))
        for code, dmap in (raw.get("prices") or {}).items():
            bucket = prices.setdefault(str(code).upper(), {})
            for d, vals in (dmap or {}).items():
                bucket[str(d)[:10]] = vals
        for d, val in (raw.get("taiex") or {}).items():
            if safe_float(val) is not None:
                taiex[str(d)[:10]] = float(val)
        for row in (raw.get("dividends") or []):
            if len(row) >= 3 and safe_float(row[2]) is not None:
                key = (str(row[0]).upper(), str(row[1])[:10])
                div_map[key] = float(row[2])
        for sid, dmap in (raw.get("fred") or {}).items():
            bucket = fred.setdefault(str(sid), {})
            for d, val in (dmap or {}).items():
                if safe_float(val) is not None:
                    bucket[str(d)[:10]] = float(val)
        for d, val in (raw.get("foreign_flows") or {}).items():
            if safe_float(val) is not None:
                foreign_flows[str(d)[:10]] = float(val)
        for fail in (raw.get("failures") or []):
            failures.append(fail)

    sorted_prices = {code: dict(sorted(dmap.items())) for code, dmap in sorted(prices.items())}
    sorted_taiex = dict(sorted(taiex.items()))
    sorted_divs = [[code, ex_d, amt] for (code, ex_d), amt in sorted(div_map.items(), key=lambda x: (x[0][1], x[0][0]))]
    sorted_fred = {sid: dict(sorted(dmap.items())) for sid, dmap in sorted(fred.items())}
    sorted_flows = dict(sorted(foreign_flows.items()))

    coverage = {}
    for code, dmap in sorted_prices.items():
        ks = sorted(dmap.keys())
        coverage[code] = {"days": len(ks), "start": ks[0] if ks else None, "end": ks[-1] if ks else None}
    tx_ks = sorted(sorted_taiex.keys())
    coverage["_TAIEX"] = {"days": len(tx_ks), "start": tx_ks[0] if tx_ks else None, "end": tx_ks[-1] if tx_ks else None}

    merged = {
        "meta": {
            "merged_sources": sources,
            "tickers": sorted(sorted_prices.keys()),
            "coverage": coverage,
            "dividends_count": len(sorted_divs),
            "fred_series": {sid: {"days": len(m), "start": min(m) if m else None, "end": max(m) if m else None} for sid, m in sorted_fred.items()},
        },
        "prices": sorted_prices,
        "taiex": sorted_taiex,
        "dividends": sorted_divs,
        "fred": sorted_fred,
        "foreign_flows": sorted_flows,
        "failures": failures,
    }
    if output_path:
        parent = os.path.dirname(os.path.abspath(output_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = output_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(merged, f, ensure_ascii=False)
        os.replace(tmp, output_path)
    return merged


def _enrich_valve_events_with_benchmarks(valve_events, bench_daily, v2_std_daily):
    """為每筆現金閥觸發事件補上同期 0050 含息總報酬與 v2 標準滿倉報酬，便於量化評估是否真避開主跌段。"""
    b_map = {r["date"]: float(r["nav"]) for r in (bench_daily or [])}
    s_map = {r["date"]: float(r["nav"]) for r in (v2_std_daily or [])}
    for ep in (valve_events or []):
        o_d = ep["open_date"]
        c_d = ep.get("eval_end_date") or ep.get("close_date") or o_d
        if o_d in b_map and c_d in b_map and b_map[o_d] > 0:
            ep["bench_0050_total_return_pct"] = round((b_map[c_d] / b_map[o_d] - 1.0) * 100.0, 2)
        else:
            ep["bench_0050_total_return_pct"] = None
        if o_d in s_map and c_d in s_map and s_map[o_d] > 0:
            ep["v2_standard_return_pct"] = round((s_map[c_d] / s_map[o_d] - 1.0) * 100.0, 2)
            if ep.get("portfolio_return_pct") is not None:
                ep["valve_net_effect_vs_v2_pct"] = round(ep["portfolio_return_pct"] - ep["v2_standard_return_pct"], 2)
            else:
                ep["valve_net_effect_vs_v2_pct"] = None
        else:
            ep["v2_standard_return_pct"] = None
            ep["valve_net_effect_vs_v2_pct"] = None


def run_v21_bear_stress_suite(
    dataset,
    start_date="2022-01-03",
    end_date="2026-12-31",
    initial_capital=INITIAL_CAPITAL_TWD,
    fee_config=None,
    segments=DEFAULT_5Y_SEGMENTS,
):
    """
    執行完整 5 年（2022–2026）v2.1 熊市現金閥壓力測試套件：
    1. Baseline A（0050 含息再投入）
    2. v2 現行上線版（standard、100% 滿倉）
    3. v2 寬區間版（wide、100% 滿倉）
    4. v2.1-A 溫和熊市現金閥（20% 真現金、標準門檻）
    5. v2.1-B 積極熊市現金閥（35% 真現金、標準門檻）
    6. 門檻微調敏感度（strict / standard / loose × 20% 與 35%）
    """
    res_a = run_baseline_a(
        dataset, start_date=start_date, end_date=end_date,
        initial_capital=initial_capital, fee_config=fee_config,
    )
    b_cum = res_a["summary"]["cum_return_pct"]
    b_cagr = res_a["summary"]["cagr_pct"]

    def _run_v2(strat_key, display_name, pol):
        r = run_candidate_v2(
            dataset, policy=pol, start_date=start_date, end_date=end_date,
            initial_capital=initial_capital, fee_config=fee_config,
        )
        r["summary"]["strategy_id"] = strat_key
        r["summary"]["strategy_name"] = display_name
        r["summary"]["alpha_vs_0050_pct"] = round(r["summary"]["cum_return_pct"] - b_cum, 2)
        r["summary"]["cagr_alpha_vs_0050_pct"] = round(r["summary"]["cagr_pct"] - b_cagr, 2)
        return r

    res_std = _run_v2(
        "v2_standard",
        "v2 現行上線版｜standard 滿倉",
        make_production_v2_policy(band_profile="standard"),
    )
    res_wide = _run_v2(
        "v2_wide",
        "v2 寬區間版｜wide 滿倉",
        make_production_v2_policy(band_profile="wide"),
    )
    res_v21_20 = _run_v2(
        "v2_1_cash20",
        "v2.1-A｜溫和熊市現金閥 (20%現金)",
        make_production_v2_policy(
            band_profile="standard",
            bear_cash_valve=make_bear_valve_config(target_cash_pct=20.0, preset="standard"),
        ),
    )
    res_v21_35 = _run_v2(
        "v2_1_cash35",
        "v2.1-B｜積極熊市現金閥 (35%現金)",
        make_production_v2_policy(
            band_profile="standard",
            bear_cash_valve=make_bear_valve_config(target_cash_pct=35.0, preset="standard"),
        ),
    )

    strategies = {
        "baseline_a": res_a,
        "v2_standard": res_std,
        "v2_wide": res_wide,
        "v2_1_cash20": res_v21_20,
        "v2_1_cash35": res_v21_35,
    }

    for key, res in strategies.items():
        res["segments"] = compute_segmented_metrics(res["daily"], segments=segments, initial_capital=initial_capital)
        if "valve_events" in res:
            _enrich_valve_events_with_benchmarks(res["valve_events"], res_a["daily"], res_std["daily"])

    # 門檻穩健性微調敏感度（strict / standard / loose × 20% 與 35%）
    valve_sensitivity = []
    for cash_pct in (20.0, 35.0):
        for preset in ("strict", "standard", "loose"):
            vcfg = make_bear_valve_config(target_cash_pct=cash_pct, preset=preset)
            pol = make_production_v2_policy(band_profile="standard", bear_cash_valve=vcfg)
            r = _run_v2(
                f"v2_1_cash{int(cash_pct)}_{preset}",
                f"v2.1 ({int(cash_pct)}%現金 / {BEAR_VALVE_THRESHOLD_PRESETS[preset]['label']})",
                pol,
            )
            segs = compute_segmented_metrics(r["daily"], segments=segments, initial_capital=initial_capital)
            seg_by_id = {s["segment_id"]: s for s in segs}
            _enrich_valve_events_with_benchmarks(r["valve_events"], res_a["daily"], res_std["daily"])
            valve_sensitivity.append({
                "cash_pct": int(cash_pct),
                "preset": preset,
                "label": f"{int(cash_pct)}%現金｜{BEAR_VALVE_THRESHOLD_PRESETS[preset]['label']}",
                "summary": r["summary"],
                "segments": seg_by_id,
                "valve_events": r["valve_events"],
            })

    return {
        "start_date": start_date,
        "end_date": end_date,
        "strategies": strategies,
        "valve_sensitivity": valve_sensitivity,
    }


def format_bear_stress_markdown(suite):
    """產出 5 年全期總表、分段拆解表、現金閥觸發事件紀錄與門檻微調敏感度 Markdown。"""
    order = ("baseline_a", "v2_standard", "v2_wide", "v2_1_cash20", "v2_1_cash35")
    strats = suite["strategies"]

    lines = [
        f"## 5 年全期（{suite['start_date']} ～ {suite['end_date']}）橫向總表",
        "",
        "| 策略 | 期末淨值 (NT$) | 累積報酬 | CAGR | MDD | 年化波動 | Sharpe | 年化換手 | 總稅費 (NT$) | 平均現金 | vs 0050 Alpha | 2330 穿透峰值 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in order:
        s = strats[k]["summary"]
        sh = f"{s['sharpe']:.2f}" if s.get("sharpe") is not None else "N/A"
        vol = f"{s['vol_ann_pct']:.2f}%" if s.get("vol_ann_pct") is not None else "N/A"
        lines.append(
            f"| {s['strategy_name']} | {s['final_nav_twd']:,.0f} | {s['cum_return_pct']:+.2f}% | {s['cagr_pct']:+.2f}% "
            f"| {s['mdd_pct']:.2f}% | {vol} | {sh} | {s['turnover_ann_pct']:.1f}% | {s['total_cost_twd']:,} "
            f"| {s['avg_cash_pct']:.1f}% | {s['alpha_vs_0050_pct']:+.2f}% | {s['tsmc_exposure_peak_pct']:.1f}% |"
        )

    # 分段拆解表
    seg_defs = [(sg["segment_id"], sg["label"]) for sg in strats["baseline_a"]["segments"]]
    lines.extend(["", "## 分段拆解表（報酬 / MDD）", ""])
    hdr = "| 策略 | " + " | ".join(f"{lbl} 報酬 / MDD" for _sid, lbl in seg_defs) + " |"
    sep = "|---|" + "|".join("---:" for _ in seg_defs) + "|"
    lines.extend([hdr, sep])
    for k in order:
        s = strats[k]["summary"]
        seg_map = {sg["segment_id"]: sg for sg in strats[k]["segments"]}
        cells = []
        for sid, _lbl in seg_defs:
            sg = seg_map.get(sid) or {}
            if sg.get("return_pct") is None:
                cells.append("N/A")
            else:
                cells.append(f"{sg['return_pct']:+.2f}% / {sg['mdd_pct']:.2f}%")
        lines.append(f"| {s['strategy_name']} | " + " | ".join(cells) + " |")

    # 現金閥事件紀錄
    for k in ("v2_1_cash20", "v2_1_cash35"):
        evts = strats[k].get("valve_events") or []
        lines.extend([
            "",
            f"## 現金閥事件紀錄：{strats[k]['summary']['strategy_name']}（共 {len(evts)} 次）",
            "",
            "| # | 開閥日 | 關閥日 | 停留交易日 | 期間加權 | 期間 0050(含息) | 期間本策略 vs v2標準 | 判定 | 開閥觸發條件 | 關閥觸發條件 |",
            "|---:|---|---|---:|---:|---:|---:|---|---|---|",
        ])
        if not evts:
            lines.append("| - | 無觸發 | - | 0 | - | - | - | - | - | - |")
        for ep in evts:
            tx_s = f"{ep['taiex_return_pct']:+.2f}%" if ep.get("taiex_return_pct") is not None else "N/A"
            b_ret = ep.get("bench_0050_total_return_pct")
            if b_ret is None:
                b_ret = ep.get("bench_0050_price_return_pct")
            b_s = f"{b_ret:+.2f}%" if b_ret is not None else "N/A"
            p_ret = ep.get("portfolio_return_pct")
            std_ret = ep.get("v2_standard_return_pct")
            eff = ep.get("valve_net_effect_vs_v2_pct")
            cmp_s = f"{p_ret:+.2f}% vs {std_ret:+.2f}% ({eff:+.2f}%)" if (p_ret is not None and std_ret is not None and eff is not None) else "N/A"
            lines.append(
                f"| {ep['episode']} | {ep['open_date']} | {ep['close_date'] or '未關閥'} | {ep['holding_trading_days']} "
                f"| {tx_s} | {b_s} | {cmp_s} | {ep['verdict']} | {ep['open_trigger']} | {ep['close_trigger'] or '-'} |"
            )

    # 門檻微調敏感度表
    sens = suite.get("valve_sensitivity") or []
    if sens:
        lines.extend([
            "",
            "## 門檻微調敏感度檢查（嚴格 vs 標準 vs 寬鬆）",
            "",
            "| 現金閥設定 | 觸發次數 / 開閥日數 | 平均現金 | 5年累積報酬 | CAGR | 全期 MDD | Sharpe | 2022 熊市報酬 / MDD | 2023 復甦報酬 | 2024–2026 報酬 | vs 0050 Alpha |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for item in sens:
            s = item["summary"]
            sm = item["segments"]
            s22 = sm.get("2022_bear") or {}
            s23 = sm.get("2023_recovery") or {}
            s24 = sm.get("2024_2026_bull_pullback") or {}
            sh = f"{s['sharpe']:.2f}" if s.get("sharpe") is not None else "N/A"
            c22 = f"{s22['return_pct']:+.2f}% / {s22['mdd_pct']:.2f}%" if s22.get("return_pct") is not None else "N/A"
            c23 = f"{s23['return_pct']:+.2f}%" if s23.get("return_pct") is not None else "N/A"
            c24 = f"{s24['return_pct']:+.2f}%" if s24.get("return_pct") is not None else "N/A"
            lines.append(
                f"| {item['label']} | {s.get('valve_trigger_count', 0)}次 / {s.get('valve_open_days', 0)}日 | {s['avg_cash_pct']:.1f}% "
                f"| {s['cum_return_pct']:+.2f}% | {s['cagr_pct']:+.2f}% | {s['mdd_pct']:.2f}% | {sh} "
                f"| {c22} | {c23} | {c24} | {s['alpha_vs_0050_pct']:+.2f}% |"
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 資料載入與報表格式化
# ---------------------------------------------------------------------------
def load_dataset_from_cache(cache_path, splits=KNOWN_TW_ETF_SPLITS, foreign_flows=None):
    """由官方回補快取 JSON 載入 BacktestDataset。"""
    with open(cache_path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    prices, volumes, turnovers = {}, {}, {}
    for code, dmap in (raw.get("prices") or {}).items():
        p_out, v_out, t_out = {}, {}, {}
        for d, vals in dmap.items():
            if isinstance(vals, list) and vals:
                c = safe_float(vals[0])
                if c and c > 0:
                    p_out[d] = c
                    if len(vals) >= 2 and safe_float(vals[1]) is not None:
                        v_out[d] = safe_float(vals[1])
                    if len(vals) >= 3 and safe_float(vals[2]) is not None:
                        t_out[d] = safe_float(vals[2])
            elif safe_float(vals):
                p_out[d] = safe_float(vals)
        prices[code] = p_out
        volumes[code] = v_out
        turnovers[code] = t_out

    taiex = {d: float(v) for d, v in (raw.get("taiex") or {}).items() if safe_float(v)}
    dividends = [
        (str(r[0]).upper(), str(r[1])[:10], float(r[2]))
        for r in (raw.get("dividends") or [])
        if len(r) >= 3 and safe_float(r[2])
    ]
    macro = {}
    for sid, dmap in (raw.get("fred") or {}).items():
        macro[sid] = {d: float(v) for d, v in dmap.items() if safe_float(v) is not None}

    flows = dict(foreign_flows or {})
    for d, v in (raw.get("foreign_flows") or {}).items():
        if safe_float(v) is not None:
            flows[d] = float(v)

    return BacktestDataset(
        prices=prices,
        taiex=taiex,
        volumes=volumes,
        turnovers=turnovers,
        dividends=dividends,
        splits=list(splits or ()),
        macro=macro,
        foreign_flows=flows,
    )


def format_comparison_markdown(comparison, sensitivity=None):
    """產出 Markdown 橫向比較表與敏感度分析表。"""
    rows = [
        comparison["baseline_a"]["summary"],
        comparison["baseline_b"]["summary"],
        comparison["candidate_v2"]["summary"],
    ]
    lines = [
        "## 三組策略橫向比較表",
        "",
        "| 策略 | 期末淨值 (NT$) | 累積報酬 | CAGR | MDD | 年化波動度 | Sharpe | 年化換手率 | 總成本(手續費+稅) | vs 0050 Alpha | 平均現金 | 2330 穿透峰值 / 警戒日(次) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in rows:
        sh = f"{s['sharpe']:.2f}" if s.get("sharpe") is not None else "N/A"
        vol = f"{s['vol_ann_pct']:.2f}%" if s.get("vol_ann_pct") is not None else "N/A"
        lines.append(
            f"| {s['strategy_name']} | {s['final_nav_twd']:,.0f} | {s['cum_return_pct']:+.2f}% | {s['cagr_pct']:+.2f}% "
            f"| {s['mdd_pct']:.2f}% | {vol} | {sh} | {s['turnover_ann_pct']:.1f}% | NT$ {s['total_cost_twd']:,} ({s['cost_drag_pct']:.2f}%) "
            f"| {s['alpha_vs_0050_pct']:+.2f}% | {s['avg_cash_pct']:.1f}% | {s['tsmc_exposure_peak_pct']:.1f}% / {s['tsmc_soft_warning_days']}日({s['tsmc_soft_warning_episodes']}次) |"
        )

    if sensitivity:
        dim_titles = (
            ("cooldown_days", "冷卻期敏感度（交易日）"),
            ("rebalance_threshold", "換倉金額與偏離門檻敏感度"),
            ("dividend_reinvest_threshold", "股息／零頭再投入門檻敏感度"),
            ("band_width", "三大類彈性區間寬度敏感度"),
        )
        for key, title in dim_titles:
            items = sensitivity.get(key) or []
            if not items:
                continue
            lines.extend([
                "",
                f"### {title}",
                "",
                "| 參數設定 | 累積報酬 | CAGR | MDD | 年化波動 | Sharpe | 年化換手 | 總成本 (NT$) | 換倉日/總筆數 | vs 0050 Alpha | 2330 峰值 |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ])
            for s in items:
                sh = f"{s['sharpe']:.2f}" if s.get("sharpe") is not None else "N/A"
                vol = f"{s['vol_ann_pct']:.2f}%" if s.get("vol_ann_pct") is not None else "N/A"
                lines.append(
                    f"| {s['label']} | {s['cum_return_pct']:+.2f}% | {s['cagr_pct']:+.2f}% | {s['mdd_pct']:.2f}% "
                    f"| {vol} | {sh} | {s['turnover_ann_pct']:.1f}% | {s['total_cost_twd']:,} "
                    f"| {s['rebalance_days']}日 / {s['trade_count']}筆 | {s['alpha_vs_0050_pct']:+.2f}% | {s['tsmc_exposure_peak_pct']:.1f}% |"
                )

    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="twfin 模擬投組 v2 零未來資料 Walk-Forward 歷史回測")
    parser.add_argument("--cache", required=True, help="官方歷史資料快取 JSON 路徑")
    parser.add_argument("--start", default=None, help="回測起始日 YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="回測結束日 YYYY-MM-DD")
    parser.add_argument("--cooldown", type=int, default=20, help="Candidate v2 冷卻期（交易日）")
    parser.add_argument("--min-trade", type=float, default=50_000.0, help="Candidate v2 最低換倉金額 (TWD)")
    parser.add_argument("--min-drift", type=float, default=5.0, help="Candidate v2 最低偏離門檻 (%)")
    parser.add_argument("--div-threshold", type=float, default=2_500.0, help="Candidate v2 股息再投入門檻 (TWD)")
    parser.add_argument("--band-profile", default="standard", choices=("narrow", "standard", "wide"))
    parser.add_argument("--tsmc-warn", type=float, default=45.0, help="穿透式 2330 曝險軟警戒線 (%)")
    parser.add_argument("--sensitivity", action="store_true", help="同時執行核心參數敏感度掃描")
    parser.add_argument("--bear-stress", action="store_true", help="執行 v2.1 5 年熊市現金閥壓力測試套件")
    parser.add_argument("--json-out", default=None, help="輸出完整 JSON 結果路徑")
    parser.add_argument("--md-out", default=None, help="輸出 Markdown 摘要表路徑")
    args = parser.parse_args(argv)

    dataset = load_dataset_from_cache(args.cache)
    anomalies = detect_unrecorded_splits(dataset.prices, dataset.splits)
    if anomalies:
        print(f"[WARNING] 偵測到未登錄價格跳動：{anomalies}", file=sys.stderr)

    if args.bear_stress:
        suite = run_v21_bear_stress_suite(
            dataset,
            start_date=args.start or "2022-01-03",
            end_date=args.end or "2026-12-31",
        )
        md = format_bear_stress_markdown(suite)
        if args.md_out:
            with open(args.md_out, "w", encoding="utf-8", newline="\n") as f:
                f.write(md)
        if args.json_out:
            payload = {
                "anomalies": anomalies,
                "start_date": suite["start_date"],
                "end_date": suite["end_date"],
                "strategies": {
                    k: {
                        "summary": v["summary"],
                        "segments": v["segments"],
                        "trades_count": len(v["trades"]),
                        **({"valve_events": v["valve_events"]} if "valve_events" in v else {}),
                    }
                    for k, v in suite["strategies"].items()
                },
                "valve_sensitivity": suite["valve_sensitivity"],
            }
            with open(args.json_out, "w", encoding="utf-8", newline="\n") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        print(md)
        return 0

    pol = V2PolicyConfig(
        band_profile=args.band_profile,
        cooldown_trading_days=args.cooldown,
        min_trade_amount_twd=args.min_trade,
        min_drift_pct=args.min_drift,
        dividend_reinvest_threshold_twd=args.div_threshold,
        tsmc_soft_warning_pct=args.tsmc_warn,
    )
    comp = run_comparison(dataset, v2_policy=pol, start_date=args.start, end_date=args.end)
    sens = run_sensitivity_suite(dataset, base_policy=pol, start_date=args.start, end_date=args.end) if args.sensitivity else None

    md = format_comparison_markdown(comp, sensitivity=sens)
    if args.md_out:
        with open(args.md_out, "w", encoding="utf-8", newline="\n") as f:
            f.write(md)
    if args.json_out:
        payload = {
            "anomalies": anomalies,
            "comparison": {k: v["summary"] for k, v in comp.items()},
            "trades_count": {k: len(v["trades"]) for k, v in comp.items()},
            "sensitivity": sens,
        }
        with open(args.json_out, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
