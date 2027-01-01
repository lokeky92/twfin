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
    BENCHMARK_TICKER,
    DEFAULT_FEE_CONFIG,
    HIGH_DIVIDEND_TICKERS,
    INITIAL_CAPITAL_TWD,
    MARKET_CAP_TICKERS,
    calc_trade_costs,
    classify_asset_type,
    is_excluded_ticker,
)
from paper_portfolio_data import CORE_UNIVERSE  # noqa: E402
import paper_portfolio_rules as ppr  # noqa: E402

# ---------------------------------------------------------------------------
# 分類常數與穿透式台積電 (2330) 權重表（對齊 twfin_intelligence.db etf_holdings）
# ---------------------------------------------------------------------------
V2_MARKET_CAP_TICKERS = ("0050", "006208")
V2_SEMI_CORE_TICKERS = ("0052",)
V2_HIGH_DIV_TICKERS = ("00713", "0056", "00878", "00919")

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

# 來源：twfin_intelligence.db etf_holdings (as_of 2026-11-20 投信公開月報穿透對齊)
DEFAULT_TSMC_WEIGHTS = {
    "2330": 1.000,
    "0052": 0.632,
    "006208": 0.569,
    "0050": 0.568,
    "00891": 0.204,
    "0056": 0.000,
    "00713": 0.000,
    "00878": 0.000,
    "00919": 0.000,
}

# 已知台股核心 ETF 官方分割事件 (ticker, 恢復交易生效日 ISO, 分割倍數)
# - 0050：2025-06-11~17 暫停交易，2025-06-18 以 1 拆 4 恢復交易 (188.65 -> 47.57)
# - 0052：2025-11-19~25 暫停交易，2025-11-26 以 1 拆 7 恢復交易 (245.30 -> 35.35)
KNOWN_TW_ETF_SPLITS = (
    ("0050", "2025-06-18", 4.0),
    ("0052", "2025-11-26", 7.0),
)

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

# 三大類彈性區間設定 (min_pct, neutral_pct, max_pct)，中性合計必為 100.0%
BAND_PROFILES = {
    "narrow": {
        "market_cap": (40.0, 47.5, 55.0),
        "semi_core": (15.0, 22.5, 30.0),
        "high_div": (22.5, 30.0, 37.5),
    },
    "standard": {
        "market_cap": (30.0, 47.5, 65.0),
        "semi_core": (10.0, 22.5, 40.0),
        "high_div": (15.0, 30.0, 45.0),
    },
    "wide": {
        "market_cap": (25.0, 47.5, 70.0),
        "semi_core": (5.0, 22.5, 45.0),
        "high_div": (10.0, 30.0, 55.0),
    },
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
class V2PolicyConfig:
    """Candidate v2 彈性滿倉輪動策略參數。"""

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

    def resolved_bands(self):
        if self.custom_bands:
            return copy.deepcopy(self.custom_bands)
        if self.band_profile not in BAND_PROFILES:
            raise ValueError(f"不支援的 band_profile：{self.band_profile!r}")
        return copy.deepcopy(BAND_PROFILES[self.band_profile])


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


def _clamp(val, lo=-1.0, hi=1.0):
    return max(lo, min(hi, float(val)))


def _lin_map(x, x0, y0, x1, y1):
    if x is None:
        return None
    if x0 == x1:
        return y0
    t = max(0.0, min(1.0, (float(x) - float(x0)) / (float(x1) - float(x0))))
    return y0 + (y1 - y0) * t


def _simple_ma(values, window):
    if len(values) < window:
        return None
    return sum(values[-window:]) / float(window)


def _pct_return(values, lookback):
    if len(values) <= lookback or not values[-1 - lookback]:
        return None
    return (values[-1] / values[-1 - lookback] - 1.0) * 100.0


def compute_regime_signal(pit, as_of_date, policy=None):
    """
    嚴格無未來資料（僅用 < as_of_date）計算複合景氣/風險情緒訊號：
    回傳 dict：{
      regime_score: [-1, +1]（正=偏多成長，負=偏空防禦）,
      semi_tilt: [-1, +1]（正=半導體強於大盤，負=市值核心優於半導體）,
      components: {...},
      signals_used: [...]
    }
    """
    pol = policy or V2PolicyConfig()
    components = {}
    weighted_terms = []

    # 1. 大盤均線趨勢與乖離（權重 0.35）
    tx = pit.taiex_before(as_of_date, limit=130)
    if len(tx) >= 20:
        tx_closes = [c for _d, c in tx]
        last_tx = tx_closes[-1]
        ma20 = _simple_ma(tx_closes, 20)
        ma60 = _simple_ma(tx_closes, 60) if len(tx_closes) >= 60 else ma20
        bias60 = (last_tx / ma60 - 1.0) * 100.0 if ma60 else 0.0
        ma_spread = (ma20 / ma60 - 1.0) * 100.0 if (ma20 and ma60) else 0.0
        trend_raw = 0.70 * _lin_map(bias60, -6.0, -1.0, 6.0, 1.0) + 0.30 * _lin_map(ma_spread, -4.0, -1.0, 4.0, 1.0)
        # 極端正乖離過熱保護（> +12% 溫和降溫，避免追高）
        if bias60 > 12.0:
            overheat_pen = min(0.45, (bias60 - 12.0) * 0.04)
            trend_raw -= overheat_pen
        s_trend = round(_clamp(trend_raw), 4)
        components["taiex_bias60_pct"] = round(bias60, 2)
        components["taiex_trend_score"] = s_trend
        weighted_terms.append((0.35, s_trend, "taiex_trend"))

    # 2. FRED VIX 恐慌指標（權重 0.25）
    vix_pts = pit.macro_before("VIXCLS", as_of_date, limit=25)
    if vix_pts:
        vix_val = vix_pts[-1][1]
        if vix_val <= 20.0:
            s_vix = _lin_map(vix_val, 13.0, 1.0, 20.0, 0.0)
        else:
            s_vix = _lin_map(vix_val, 20.0, 0.0, 32.0, -1.0)
        s_vix = round(_clamp(s_vix), 4)
        components["vix"] = round(vix_val, 2)
        components["vix_score"] = s_vix
        weighted_terms.append((0.25, s_vix, "vix"))

    # 3. FRED 美債 10Y 殖利率壓力（權重 0.15）
    dgs10_pts = pit.macro_before("DGS10", as_of_date, limit=25)
    if dgs10_pts:
        y_now = dgs10_pts[-1][1]
        y_level_score = _lin_map(y_now, 3.6, 1.0, 5.0, -1.0)
        if len(dgs10_pts) >= 20:
            y_chg = y_now - dgs10_pts[-20][1]
            y_chg_score = _lin_map(y_chg, -0.45, 1.0, 0.45, -1.0)
            s_y10 = 0.50 * y_level_score + 0.50 * y_chg_score
            components["us10y_20d_chg"] = round(y_chg, 3)
        else:
            s_y10 = y_level_score
        s_y10 = round(_clamp(s_y10), 4)
        components["us10y"] = round(y_now, 3)
        components["us10y_score"] = s_y10
        weighted_terms.append((0.15, s_y10, "us10y"))

    # 4. 成長 vs 防禦相對動能（權重 0.15）與半導體相對強弱 semi_tilt
    mcap_ser = pit.split_adjusted_closes_before(pol.market_cap_primary, as_of_date, limit=80)
    semi_ser = pit.split_adjusted_closes_before(pol.semi_core_primary, as_of_date, limit=80)
    hdiv_ser = pit.split_adjusted_closes_before(pol.defensive_high_div_ticker, as_of_date, limit=80)
    mcap_closes = [x[1] for x in mcap_ser]
    semi_closes = [x[1] for x in semi_ser]
    hdiv_closes = [x[1] for x in hdiv_ser]

    lb = 60 if (len(mcap_closes) > 60 and len(hdiv_closes) > 60) else 20
    r_mcap = _pct_return(mcap_closes, lb)
    r_hdiv = _pct_return(hdiv_closes, lb)
    if r_mcap is not None and r_hdiv is not None:
        spread_gh = r_mcap - r_hdiv
        s_rel = round(_clamp(_lin_map(spread_gh, -10.0, -1.0, 10.0, 1.0)), 4)
        components["growth_vs_defensive_spread_pct"] = round(spread_gh, 2)
        components["rel_momentum_score"] = s_rel
        weighted_terms.append((0.15, s_rel, "rel_momentum"))

    semi_tilt = 0.0
    lb_s = 60 if (len(semi_closes) > 60 and len(mcap_closes) > 60) else 20
    r_semi = _pct_return(semi_closes, lb_s)
    r_mcap_s = _pct_return(mcap_closes, lb_s)
    if r_semi is not None and r_mcap_s is not None:
        semi_spread = r_semi - r_mcap_s
        semi_tilt = round(_clamp(_lin_map(semi_spread, -8.0, -1.0, 8.0, 1.0)), 4)
        components["semi_vs_mcap_spread_pct"] = round(semi_spread, 2)

    # 5. 外資 5 日累積買賣超（若有歷史資料，權重 0.10）
    flows = pit.flows_before(as_of_date, limit=5)
    if flows:
        f5 = sum(v for _d, v in flows)
        s_flow = round(_clamp(_lin_map(f5, -60.0, -1.0, 60.0, 1.0)), 4)
        components["foreign_5d_bil"] = round(f5, 2)
        components["foreign_flow_score"] = s_flow
        weighted_terms.append((0.10, s_flow, "foreign_flow"))

    if weighted_terms:
        w_sum = sum(w for w, _v, _name in weighted_terms)
        regime = sum(w * v for w, v, _name in weighted_terms) / w_sum
        regime = round(_clamp(regime), 4)
    else:
        regime = 0.0

    return {
        "regime_score": regime,
        "semi_tilt": semi_tilt,
        "components": components,
        "signals_used": [name for _w, _v, name in weighted_terms],
    }


def project_weights_to_bands(raw_weights, bands):
    """
    將目標權重投影至各類 [min_pct, max_pct] 區間內並精確正規化總和至 100.0%。
    """
    keys = list(bands.keys())
    mins = {k: float(bands[k][0]) for k in keys}
    maxs = {k: float(bands[k][2]) for k in keys}
    if sum(mins.values()) > 100.0 + 1e-6 or sum(maxs.values()) < 100.0 - 1e-6:
        raise ValueError(f"彈性區間無可行解：{bands}")

    w = {k: max(mins[k], min(maxs[k], float(raw_weights.get(k, 0.0)))) for k in keys}
    for _ in range(20):
        diff = 100.0 - sum(w.values())
        if abs(diff) < 1e-9:
            break
        if diff > 0:
            free = [k for k in keys if w[k] < maxs[k] - 1e-9]
            if not free:
                break
            cap_total = sum(maxs[k] - w[k] for k in free)
            for k in free:
                add = diff * ((maxs[k] - w[k]) / cap_total) if cap_total > 0 else diff / len(free)
                w[k] = min(maxs[k], w[k] + add)
        else:
            free = [k for k in keys if w[k] > mins[k] + 1e-9]
            if not free:
                break
            room_total = sum(w[k] - mins[k] for k in free)
            for k in free:
                sub = (-diff) * ((w[k] - mins[k]) / room_total) if room_total > 0 else (-diff) / len(free)
                w[k] = max(mins[k], w[k] - sub)

    # 最後微調捨入誤差，保證總和 = 100.00
    rounded = {k: round(w[k], 4) for k in keys}
    resid = round(100.0 - sum(rounded.values()), 4)
    if abs(resid) > 0:
        for k in keys:
            cand = round(rounded[k] + resid, 4)
            if mins[k] - 1e-6 <= cand <= maxs[k] + 1e-6:
                rounded[k] = cand
                break
    return rounded


def compute_dynamic_target_weights(regime_score, semi_tilt, bands):
    """
    依複合訊號 regime_score ∈ [-1, +1] 與 semi_tilt ∈ [-1, +1] 計算三大類動態目標權重（總和 100%）。
    - 防禦期（regime_score < 0）絕不退回現金，改將權重輪動至高股息防禦（最高達 high_div max）。
    - 偏多期（regime_score > 0）拉高市值核心與半導體核心，並依 semi_tilt 分配兩者比重。
    """
    s = _clamp(regime_score, -1.0, 1.0)
    st = _clamp(semi_tilt, -1.0, 1.0)

    hd_min, hd_mid, hd_max = bands["high_div"]
    mc_min, mc_mid, mc_max = bands["market_cap"]
    sc_min, sc_mid, sc_max = bands["semi_core"]

    # 高股息防禦：s = +1 -> hd_min；s = 0 -> hd_mid；s = -1 -> hd_max
    if s >= 0:
        w_hd = hd_mid - s * (hd_mid - hd_min)
    else:
        w_hd = hd_mid + (-s) * (hd_max - hd_mid)

    growth_budget = 100.0 - w_hd
    base_growth = mc_mid + sc_mid
    base_semi_share = (sc_mid / base_growth) if base_growth > 0 else 0.32
    # 偏多且半導體動能領先時調高半導體占成長部位之比例，偏空時偏向較穩健的市值核心
    semi_share = _clamp(base_semi_share + 0.08 * s + 0.07 * st, 0.15, 0.52)
    w_sc = growth_budget * semi_share
    w_mc = growth_budget - w_sc

    return project_weights_to_bands(
        {"market_cap": w_mc, "semi_core": w_sc, "high_div": w_hd},
        bands,
    )


def compute_tsmc_lookthrough_pct(holdings, total_nav, tsmc_weights=None):
    """計算投組跨持股之台積電（2330）穿透式總曝險百分比。"""
    if not holdings or not total_nav or total_nav <= 0:
        return 0.0
    wmap = tsmc_weights or DEFAULT_TSMC_WEIGHTS
    exp_twd = 0.0
    for code, h in holdings.items():
        mv = float(h.get("market_value_twd") or 0.0)
        exp_twd += mv * float(wmap.get(code, 0.0))
    return round((exp_twd / float(total_nav)) * 100.0, 2)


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

    for idx, d in enumerate(dates):
        day_px = _day_prices_map(dataset, d)
        ledger.apply_splits_for_day(d, dataset.splits, day_px)
        ledger.apply_dividends_for_day(d, dataset.dividends)

        # 1. 嚴格無未來資料計算當日目標權重（僅用 < d 資料）
        sig = compute_regime_signal(pit, d, policy=pol)
        cat_targets = compute_dynamic_target_weights(sig["regime_score"], sig["semi_tilt"], bands)

        # 參考前收盤價（嚴格 < d）供訊號與偏離判定；若某標的尚無前收盤則用持倉 last_price
        ref_prices = {}
        for code in set(list(ledger.holdings.keys()) + list(V2_MARKET_CAP_TICKERS) + list(V2_SEMI_CORE_TICKERS) + list(V2_HIGH_DIV_TICKERS)):
            ser = pit.split_adjusted_closes_before(code, d, limit=1)
            if ser:
                ref_prices[code] = ser[-1][1]

        rebalanced_today = False

        # 2. 首日 100% 滿倉建倉
        if not entered:
            t_targets = _ticker_targets_from_category_weights(cat_targets, day_px, pol, sig["regime_score"])
            if t_targets:
                # 預留極小手續費緩衝並依序買進，最後再將零頭補買最欠配標的
                base_cap = ledger.cash_twd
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
                            reason=f"v2首日滿倉建倉(目標{tw:.1f}%｜訊號{sig['regime_score']:+.2f})",
                            tag="initial_entry",
                        )
                # 尾數清掃：若餘額仍可買進 >= 1 股最欠配標的，繼續滿倉不留多餘現金
                for _ in range(4):
                    if not ledger.holdings:
                        break
                    cur_w, _cmv, _tmv, nav_now = _estimate_category_weights(ledger, day_px)
                    deficits = sorted(
                        [(cat_targets[cat] - cur_w[cat], cat) for cat in ("market_cap", "semi_core", "high_div")],
                        reverse=True,
                    )
                    bought_more = False
                    for _gap, cat in deficits:
                        cands = [c for c in t_targets if _category_of_v2(c) == cat and c in day_px]
                        if not cands:
                            continue
                        pick = cands[0]
                        qty = _max_affordable_odd_shares(pick, ledger.cash_twd, ledger.cash_twd, day_px[pick], ledger.fee_config)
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

        # 3. 後續交易日：冷卻期滿且達偏離與最低換倉金額門檻 → 同日一賣一買零現金換股
        if entered and not rebalanced_today:
            # 用 < d 價格估算現行權重（零未來資料觸發判定）
            cur_cat_w, cat_mv, ticker_mv, est_nav = _estimate_category_weights(ledger, ref_prices)
            cat_drift = {c: cat_targets[c] - cur_cat_w[c] for c in ("market_cap", "semi_core", "high_div")}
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
                t_targets = _ticker_targets_from_category_weights(cat_targets, day_px, pol, sig["regime_score"])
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
                                    reason=f"v2零現金換股賣超配{cat}(現{cur_cat_w[cat]:.1f}%->目標{cat_targets[cat]:.1f}%｜訊號{sig['regime_score']:+.2f})",
                                    tag="rebalance",
                                )
                                rem_sell -= rec["gross_amount"]
                                sold_any = True

                    # Step 3b: 同日立即將賣出淨所得＋可用現金全數買進欠配類別
                    if sold_any and ledger.cash_twd > 0:
                        avail_for_buy = ledger.cash_twd
                        total_under_gap = sum((cat_drift[c] / 100.0) * est_nav for c in buyable_under)
                        for cat in sorted(buyable_under, key=lambda c: cat_drift[c], reverse=True):
                            share_ratio = ((cat_drift[cat] / 100.0) * est_nav / total_under_gap) if total_under_gap > 0 else (1.0 / len(buyable_under))
                            cat_budget = min(avail_for_buy * share_ratio, ledger.cash_twd)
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
                                ledger.execute_order(
                                    d, "BUY", pick, qty, px,
                                    reason=f"v2同日零現金換股買欠配{cat}(現{cur_cat_w[cat]:.1f}%->目標{cat_targets[cat]:.1f}%)",
                                    tag="rebalance",
                                )

                        # 掃淨換股後零頭現金買進最欠配標的
                        top_under = max(buyable_under, key=lambda c: cat_drift[c])
                        cands = [code for code in t_targets if _category_of_v2(code) == top_under and code in day_px]
                        if cands:
                            pick = cands[0]
                            qty = _max_affordable_odd_shares(pick, ledger.cash_twd, ledger.cash_twd, day_px[pick], ledger.fee_config)
                            if qty >= 1:
                                ledger.execute_order(
                                    d, "BUY", pick, qty, day_px[pick],
                                    reason=f"v2換股零頭清掃補買{top_under}",
                                    tag="rebalance",
                                )

                        last_rebal_idx = idx
                        rebalanced_today = True

            # 4. 股息／零頭達門檻即以盤中零股再投入最欠配類別（不受再平衡冷卻期限制）
            if (not rebalanced_today) and ledger.cash_twd >= float(pol.dividend_reinvest_threshold_twd):
                t_targets = _ticker_targets_from_category_weights(cat_targets, day_px, pol, sig["regime_score"])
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
                    qty = _max_affordable_odd_shares(pick, ledger.cash_twd, ledger.cash_twd, px, ledger.fee_config)
                    if qty >= 1:
                        ledger.execute_order(
                            d, "BUY", pick, qty, px,
                            reason=f"v2股息/零頭達NT${pol.dividend_reinvest_threshold_twd:,.0f}零股再投入最欠配{cat}({pick})",
                            tag="dividend_reinvest",
                        )
                        break

        ledger.mark_to_market(
            d,
            day_px,
            extra={
                "regime_score": sig["regime_score"],
                "semi_tilt": sig["semi_tilt"],
                "target_weights": cat_targets,
            },
        )

    summary = summarize_backtest_result(
        "candidate_v2",
        f"Candidate v2｜彈性滿倉輪動({pol.band_profile}/CD{pol.cooldown_trading_days}/Min{int(pol.min_trade_amount_twd/1000)}k)",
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
            }
        },
    )
    return {"summary": summary, "daily": ledger.daily_records, "trades": ledger.trades}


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
    parser.add_argument("--json-out", default=None, help="輸出完整 JSON 結果路徑")
    parser.add_argument("--md-out", default=None, help="輸出 Markdown 摘要表路徑")
    args = parser.parse_args(argv)

    dataset = load_dataset_from_cache(args.cache)
    anomalies = detect_unrecorded_splits(dataset.prices, dataset.splits)
    if anomalies:
        print(f"[WARNING] 偵測到未登錄價格跳動：{anomalies}", file=sys.stderr)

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
