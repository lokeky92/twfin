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
from common import now_iso, safe_float  # noqa: E402
from data_health import business_days_between, parse_date  # noqa: E402
from live_pulse import to_iso_date  # noqa: E402
from paper_portfolio_data import (  # noqa: E402
    BASE_DIR,
    CORE_UNIVERSE,
    DEFAULT_DATA_JSON_PATH,
    collect_market_snapshot,
    collect_regime_inputs,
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
# 單一來源分類常數（與 backend/paper_portfolio_backtest.py 100% 對齊，修正 0052 重複計入問題）
MARKET_CAP_TICKERS = ("0050", "006208")
SEMI_CORE_ETF_TICKERS = ("0052",)
SEMI_CORE_TICKERS = ("0052", "2330", "00891")
HIGH_DIVIDEND_TICKERS = ("00713", "0056", "00878", "00919")
EXCLUDED_TICKERS = {"00406A", "00400A", "00631L"}
EXCLUDED_NAME_KEYWORDS = ("主動", "掩護性買權", "covered call", "正2", "反1", "槓桿", "反向")

# 來源：twfin_intelligence.db etf_holdings（投信公開月報穿透對齊）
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
KNOWN_TW_ETF_SPLITS = (
    ("0050", "2025-06-18", 4.0),
    ("0052", "2025-11-26", 7.0),
)

# 三大類彈性區間設定 (min_pct, neutral_pct, max_pct)，中性中樞合計恆為 100.0%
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

TSMC_ORANGE_WARNING_PCT = 52.0
V2_ALLOWED_MODES = ("v2_flexible_full", "v1_legacy")
V2_ALLOWED_BAND_PROFILES = ("narrow", "standard", "wide")
V2_ALLOWED_REGIME_TILTS = ("auto", "growth", "balanced", "defensive")
V2_ALLOWED_HIGH_DIV_TICKERS = HIGH_DIVIDEND_TICKERS

V2_POLICY_BOUNDS = {
    "cooldown_trading_days": (15, 60),
    "min_trade_amount_twd": (30000, 120000),
    "min_drift_pct": (4.0, 10.0),
    "dividend_reinvest_threshold_twd": (1500, 5000),
    "tsmc_soft_warning_pct": (40.0, 55.0),
}

# Step 1 回測推薦之均衡預設參數
DEFAULT_V2_CONFIG = {
    "mode": "v2_flexible_full",
    "band_profile": "standard",
    "regime_tilt": "auto",
    "cooldown_trading_days": 30,
    "min_trade_amount_twd": 60000,
    "min_drift_pct": 6.0,
    "dividend_reinvest_threshold_twd": 3000,
    "tsmc_soft_warning_pct": 45.0,
    "high_div_mix": {"00713": 0.70, "0056": 0.30},
    "keep_legacy_2330": True,
}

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


class InvalidPolicyError(InvalidDecisionError, ValueError):
    """v2 Policy 設定參數不合法或超出安全護欄範圍。"""


# ---------------------------------------------------------------------------
# v2 彈性滿倉 Policy 驗證、Regime 計算、彈性區間投影與穿透曝險（單一來源）
# ---------------------------------------------------------------------------
def _is_strict_number(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def resolve_v2_config(state_or_policy=None):
    """
    從 state、policy 或 v2_config dict 安全讀取 v2 設定並自動補齊缺漏預設鍵，
    保證完全向後相容舊版 portfolio_state.json。
    """
    cfg = copy.deepcopy(DEFAULT_V2_CONFIG)
    raw = None
    if isinstance(state_or_policy, dict):
        if isinstance(state_or_policy.get("policy"), dict) and isinstance(state_or_policy["policy"].get("v2_config"), dict):
            raw = state_or_policy["policy"]["v2_config"]
        elif isinstance(state_or_policy.get("v2_config"), dict):
            raw = state_or_policy["v2_config"]
        elif any(k in state_or_policy for k in DEFAULT_V2_CONFIG):
            raw = state_or_policy
    if not isinstance(raw, dict):
        return cfg

    if isinstance(raw.get("mode"), str) and raw["mode"] in V2_ALLOWED_MODES:
        cfg["mode"] = raw["mode"]
    if isinstance(raw.get("band_profile"), str) and raw["band_profile"] in V2_ALLOWED_BAND_PROFILES:
        cfg["band_profile"] = raw["band_profile"]
    if isinstance(raw.get("regime_tilt"), str) and raw["regime_tilt"] in V2_ALLOWED_REGIME_TILTS:
        cfg["regime_tilt"] = raw["regime_tilt"]
    if _is_strict_number(raw.get("cooldown_trading_days")):
        v = float(raw["cooldown_trading_days"])
        lo, hi = V2_POLICY_BOUNDS["cooldown_trading_days"]
        if int(v) == v and lo <= int(v) <= hi:
            cfg["cooldown_trading_days"] = int(v)
    if _is_strict_number(raw.get("min_trade_amount_twd")):
        v = float(raw["min_trade_amount_twd"])
        lo, hi = V2_POLICY_BOUNDS["min_trade_amount_twd"]
        if lo <= v <= hi:
            cfg["min_trade_amount_twd"] = int(round(v))
    if _is_strict_number(raw.get("min_drift_pct")):
        v = float(raw["min_drift_pct"])
        lo, hi = V2_POLICY_BOUNDS["min_drift_pct"]
        if lo <= v <= hi:
            cfg["min_drift_pct"] = round(v, 2)
    if _is_strict_number(raw.get("dividend_reinvest_threshold_twd")):
        v = float(raw["dividend_reinvest_threshold_twd"])
        lo, hi = V2_POLICY_BOUNDS["dividend_reinvest_threshold_twd"]
        if lo <= v <= hi:
            cfg["dividend_reinvest_threshold_twd"] = int(round(v))
    if _is_strict_number(raw.get("tsmc_soft_warning_pct")):
        v = float(raw["tsmc_soft_warning_pct"])
        lo, hi = V2_POLICY_BOUNDS["tsmc_soft_warning_pct"]
        if lo <= v <= hi:
            cfg["tsmc_soft_warning_pct"] = round(v, 2)
    if isinstance(raw.get("high_div_mix"), dict) and raw["high_div_mix"]:
        mix = raw["high_div_mix"]
        if (
            all(isinstance(k, str) and k in V2_ALLOWED_HIGH_DIV_TICKERS and _is_strict_number(v) and 0.0 <= float(v) <= 1.0 for k, v in mix.items())
            and abs(sum(float(v) for v in mix.values()) - 1.0) <= 1e-4
        ):
            cfg["high_div_mix"] = {k: round(float(v), 4) for k, v in mix.items()}
    if isinstance(raw.get("keep_legacy_2330"), bool):
        cfg["keep_legacy_2330"] = raw["keep_legacy_2330"]
    return cfg


def validate_v2_policy_update(update, base_config=None):
    """
    嚴格驗證並正規化 v2 Policy 更新請求（白名單欄位、列舉值、數值型別與合法上下界）。
    拒絕越界、非法列舉、未知欄位或錯誤型別，並回傳合併後的完整 v2_config dict。
    """
    if not isinstance(update, dict) or not update:
        raise InvalidPolicyError("Policy 更新內容必須為非空 JSON 物件")

    unknown = sorted(set(update.keys()) - set(DEFAULT_V2_CONFIG.keys()))
    if unknown:
        raise InvalidPolicyError(f"不支援的 Policy 參數欄位：{', '.join(unknown)}")

    merged = resolve_v2_config(base_config)

    if "mode" in update:
        v = update["mode"]
        if not isinstance(v, str) or v not in V2_ALLOWED_MODES:
            raise InvalidPolicyError(f"mode 必須為 {' / '.join(V2_ALLOWED_MODES)}：{v!r}")
        merged["mode"] = v

    if "band_profile" in update:
        v = update["band_profile"]
        if not isinstance(v, str) or v not in V2_ALLOWED_BAND_PROFILES:
            raise InvalidPolicyError(f"band_profile 必須為 {' / '.join(V2_ALLOWED_BAND_PROFILES)}：{v!r}")
        merged["band_profile"] = v

    if "regime_tilt" in update:
        v = update["regime_tilt"]
        if not isinstance(v, str) or v not in V2_ALLOWED_REGIME_TILTS:
            raise InvalidPolicyError(f"regime_tilt 必須為 {' / '.join(V2_ALLOWED_REGIME_TILTS)}：{v!r}")
        merged["regime_tilt"] = v

    if "cooldown_trading_days" in update:
        v = update["cooldown_trading_days"]
        lo, hi = V2_POLICY_BOUNDS["cooldown_trading_days"]
        if not _is_strict_number(v) or int(v) != float(v):
            raise InvalidPolicyError(f"cooldown_trading_days 必須為整數：{v!r}")
        iv = int(v)
        if iv < lo or iv > hi:
            raise InvalidPolicyError(f"cooldown_trading_days 必須介於 {lo} 至 {hi} 交易日：{iv}")
        merged["cooldown_trading_days"] = iv

    for int_key, unit in (
        ("min_trade_amount_twd", "NT$"),
        ("dividend_reinvest_threshold_twd", "NT$"),
    ):
        if int_key in update:
            v = update[int_key]
            lo, hi = V2_POLICY_BOUNDS[int_key]
            if not _is_strict_number(v):
                raise InvalidPolicyError(f"{int_key} 必須為數值：{v!r}")
            fv = float(v)
            if fv < lo or fv > hi:
                raise InvalidPolicyError(f"{int_key} 必須介於 {unit} {lo:,} 至 {hi:,}：{v}")
            merged[int_key] = int(round(fv))

    for flt_key in ("min_drift_pct", "tsmc_soft_warning_pct"):
        if flt_key in update:
            v = update[flt_key]
            lo, hi = V2_POLICY_BOUNDS[flt_key]
            if not _is_strict_number(v):
                raise InvalidPolicyError(f"{flt_key} 必須為數值：{v!r}")
            fv = float(v)
            if fv < lo or fv > hi:
                raise InvalidPolicyError(f"{flt_key} 必須介於 {lo:.1f}% 至 {hi:.1f}%：{fv}")
            merged[flt_key] = round(fv, 2)

    if "high_div_mix" in update:
        mix = update["high_div_mix"]
        if not isinstance(mix, dict) or not mix:
            raise InvalidPolicyError("high_div_mix 必須為非空標的權重對照表")
        norm_mix = {}
        total_w = 0.0
        for raw_k, raw_v in mix.items():
            if not isinstance(raw_k, str):
                raise InvalidPolicyError(f"high_div_mix 標的代號須為字串：{raw_k!r}")
            code = raw_k.strip().upper()
            blocked, blk_msg = is_excluded_ticker(code)
            if blocked:
                raise InvalidPolicyError(blk_msg)
            if code not in V2_ALLOWED_HIGH_DIV_TICKERS:
                raise InvalidPolicyError(f"high_div_mix 僅允許高股息白名單 {'/'.join(V2_ALLOWED_HIGH_DIV_TICKERS)}：{code}")
            if not _is_strict_number(raw_v):
                raise InvalidPolicyError(f"high_div_mix[{code}] 權重須為數值：{raw_v!r}")
            w = float(raw_v)
            if w < 0.0 or w > 1.0:
                raise InvalidPolicyError(f"high_div_mix[{code}] 權重須介於 0.0 至 1.0：{w}")
            norm_mix[code] = round(w, 4)
            total_w += w
        if abs(total_w - 1.0) > 1e-4:
            raise InvalidPolicyError(f"high_div_mix 比例總和必須為 1.0（目前 {total_w:.4f}）")
        merged["high_div_mix"] = norm_mix

    if "keep_legacy_2330" in update:
        v = update["keep_legacy_2330"]
        if not isinstance(v, bool):
            raise InvalidPolicyError(f"keep_legacy_2330 必須為布林值：{v!r}")
        merged["keep_legacy_2330"] = v

    return merged


def update_policy_v2_config(state, policy_update, now_str=None):
    """僅原子更新 state['policy']['v2_config']，絕不改動既有持股、現金與歷史紀錄。"""
    s = copy.deepcopy(state)
    s.setdefault("policy", {})
    validated = validate_v2_policy_update(policy_update, base_config=s)
    s["policy"]["v2_config"] = validated
    s["updated_at"] = now_str or now_iso()
    return s


def classify_v2_category(ticker):
    """將標的歸入 v2 三大互斥分類：market_cap / semi_core / high_div（0052 專歸 semi_core，2330 歸入 semi_core）。"""
    code = str(ticker or "").strip().upper()
    if code in MARKET_CAP_TICKERS:
        return "market_cap"
    if code in SEMI_CORE_TICKERS:
        return "semi_core"
    if code in HIGH_DIVIDEND_TICKERS:
        return "high_div"
    return None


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


def project_weights_to_bands(raw_weights, bands):
    """將目標權重投影至各類 [min_pct, max_pct] 區間內並精確正規化總和至 100.0%。"""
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

    if s >= 0:
        w_hd = hd_mid - s * (hd_mid - hd_min)
    else:
        w_hd = hd_mid + (-s) * (hd_max - hd_mid)

    growth_budget = 100.0 - w_hd
    base_growth = mc_mid + sc_mid
    base_semi_share = (sc_mid / base_growth) if base_growth > 0 else 0.32
    semi_share = _clamp(base_semi_share + 0.08 * s + 0.07 * st, 0.15, 0.52)
    w_sc = growth_budget * semi_share
    w_mc = growth_budget - w_sc

    return project_weights_to_bands(
        {"market_cap": w_mc, "semi_core": w_sc, "high_div": w_hd},
        bands,
    )


def compute_regime_signal_from_series(
    taiex_closes=None,
    vix_val=None,
    dgs10_vals=None,
    mcap_closes=None,
    semi_closes=None,
    hdiv_closes=None,
    foreign_flows_5d=None,
    include_foreign_flow=True,
):
    """
    單一來源複合 Regime 訊號計算核心（由回測與線上實盤共同複用）：
    - 當 include_foreign_flow=False（實盤 shadow mode）時，BFI82U 外資 5 日買賣超僅記入
      bfi82u_shadow（active_in_weights=False），不參與實盤 regime_score 與目標權重偏移。
    """
    components = {}
    weighted_terms = []

    tx_closes = [float(x) for x in (taiex_closes or []) if safe_float(x) and float(x) > 0]
    if len(tx_closes) >= 20:
        last_tx = tx_closes[-1]
        ma20 = _simple_ma(tx_closes, 20)
        ma60 = _simple_ma(tx_closes, 60) if len(tx_closes) >= 60 else ma20
        bias60 = (last_tx / ma60 - 1.0) * 100.0 if ma60 else 0.0
        ma_spread = (ma20 / ma60 - 1.0) * 100.0 if (ma20 and ma60) else 0.0
        trend_raw = 0.70 * _lin_map(bias60, -6.0, -1.0, 6.0, 1.0) + 0.30 * _lin_map(ma_spread, -4.0, -1.0, 4.0, 1.0)
        if bias60 > 12.0:
            overheat_pen = min(0.45, (bias60 - 12.0) * 0.04)
            trend_raw -= overheat_pen
        s_trend = round(_clamp(trend_raw), 4)
        components["taiex_bias60_pct"] = round(bias60, 2)
        components["taiex_trend_score"] = s_trend
        weighted_terms.append((0.35, s_trend, "taiex_trend"))

    vix_num = safe_float(vix_val)
    if vix_num is not None:
        if vix_num <= 20.0:
            s_vix = _lin_map(vix_num, 13.0, 1.0, 20.0, 0.0)
        else:
            s_vix = _lin_map(vix_num, 20.0, 0.0, 32.0, -1.0)
        s_vix = round(_clamp(s_vix), 4)
        components["vix"] = round(vix_num, 2)
        components["vix_score"] = s_vix
        weighted_terms.append((0.25, s_vix, "vix"))

    y_vals = [float(x) for x in (dgs10_vals or []) if safe_float(x) is not None]
    if y_vals:
        y_now = y_vals[-1]
        y_level_score = _lin_map(y_now, 3.6, 1.0, 5.0, -1.0)
        if len(y_vals) >= 20:
            y_chg = y_now - y_vals[-20]
            y_chg_score = _lin_map(y_chg, -0.45, 1.0, 0.45, -1.0)
            s_y10 = 0.50 * y_level_score + 0.50 * y_chg_score
            components["us10y_20d_chg"] = round(y_chg, 3)
        else:
            s_y10 = y_level_score
        s_y10 = round(_clamp(s_y10), 4)
        components["us10y"] = round(y_now, 3)
        components["us10y_score"] = s_y10
        weighted_terms.append((0.15, s_y10, "us10y"))

    mc_c = [float(x) for x in (mcap_closes or []) if safe_float(x) and float(x) > 0]
    sc_c = [float(x) for x in (semi_closes or []) if safe_float(x) and float(x) > 0]
    hd_c = [float(x) for x in (hdiv_closes or []) if safe_float(x) and float(x) > 0]

    lb = 60 if (len(mc_c) > 60 and len(hd_c) > 60) else 20
    r_mcap = _pct_return(mc_c, lb)
    r_hdiv = _pct_return(hd_c, lb)
    if r_mcap is not None and r_hdiv is not None:
        spread_gh = r_mcap - r_hdiv
        s_rel = round(_clamp(_lin_map(spread_gh, -10.0, -1.0, 10.0, 1.0)), 4)
        components["growth_vs_defensive_spread_pct"] = round(spread_gh, 2)
        components["rel_momentum_score"] = s_rel
        weighted_terms.append((0.15, s_rel, "rel_momentum"))

    semi_tilt = 0.0
    lb_s = 60 if (len(sc_c) > 60 and len(mc_c) > 60) else 20
    r_semi = _pct_return(sc_c, lb_s)
    r_mcap_s = _pct_return(mc_c, lb_s)
    if r_semi is not None and r_mcap_s is not None:
        semi_spread = r_semi - r_mcap_s
        semi_tilt = round(_clamp(_lin_map(semi_spread, -8.0, -1.0, 8.0, 1.0)), 4)
        components["semi_vs_mcap_spread_pct"] = round(semi_spread, 2)

    # BFI82U 外資 5 日累積買賣超（實盤 shadow mode 下僅診斷記錄，不影響權重）
    flow_vals = []
    flow_latest_date = None
    for item in (foreign_flows_5d or [])[:5]:
        if isinstance(item, dict):
            fv = safe_float(item.get("foreign_billion"))
            if fv is not None:
                flow_vals.append(fv)
                if not flow_latest_date and item.get("date"):
                    flow_latest_date = str(item.get("date"))[:10]
        else:
            fv = safe_float(item)
            if fv is not None:
                flow_vals.append(fv)

    f5 = round(sum(flow_vals), 2) if flow_vals else None
    s_flow = round(_clamp(_lin_map(f5, -60.0, -1.0, 60.0, 1.0)), 4) if f5 is not None else None

    if include_foreign_flow and s_flow is not None:
        components["foreign_5d_bil"] = f5
        components["foreign_flow_score"] = s_flow
        weighted_terms.append((0.10, s_flow, "foreign_flow"))

    if weighted_terms:
        w_sum = sum(w for w, _v, _name in weighted_terms)
        regime = round(_clamp(sum(w * v for w, v, _name in weighted_terms) / w_sum), 4)
    else:
        regime = 0.0

    # 計算若將 BFI82U 納入權重時的假設差異（供 shadow 診斷與每週覆核）
    hypo_delta = 0.0
    if s_flow is not None and not include_foreign_flow:
        w_sum_base = sum(w for w, _v, _name in weighted_terms)
        num_base = sum(w * v for w, v, _name in weighted_terms)
        hypo_regime = round(_clamp((num_base + 0.10 * s_flow) / (w_sum_base + 0.10)), 4)
        hypo_delta = round(hypo_regime - regime, 4)

    bfi82u_shadow = {
        "active_in_weights": bool(include_foreign_flow and s_flow is not None),
        "source": "TWSE BFI82U",
        "as_of_date": flow_latest_date,
        "days_sampled": len(flow_vals),
        "foreign_5d_bil": f5,
        "shadow_score": s_flow,
        "hypothetical_regime_delta": hypo_delta,
        "note": (
            "已啟用於回測權重計算"
            if include_foreign_flow
            else "Shadow 診斷模式：僅記錄外資 5 日買賣超訊號，暫不參與實盤權重偏移。"
        ),
    }

    return {
        "regime_score": regime,
        "semi_tilt": semi_tilt,
        "components": components,
        "signals_used": [name for _w, _v, name in weighted_terms],
        "bfi82u_shadow": bfi82u_shadow,
    }


def apply_regime_tilt(auto_regime_score, semi_tilt, regime_tilt="auto"):
    """依使用者設定的 regime_tilt 決定實盤生效的 (effective_regime_score, effective_semi_tilt, label)。"""
    tilt = str(regime_tilt or "auto").strip().lower()
    if tilt == "growth":
        eff_r = 0.75
        eff_s = max(float(semi_tilt or 0.0), 0.25)
    elif tilt == "balanced":
        eff_r = 0.0
        eff_s = 0.0
    elif tilt == "defensive":
        eff_r = -0.80
        eff_s = min(float(semi_tilt or 0.0), -0.25)
    else:
        eff_r = float(auto_regime_score or 0.0)
        eff_s = float(semi_tilt or 0.0)

    if eff_r >= 0.20:
        label = "偏多成長"
    elif eff_r <= -0.20:
        label = "防禦輪動"
    else:
        label = "中性均衡"
    return round(_clamp(eff_r), 4), round(_clamp(eff_s), 4), label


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


def compute_tsmc_lookthrough_detail(state, tsmc_weights=None):
    """計算穿透式台積電 (2330) 曝險總值、各持股貢獻明細與綠/黃/橘燈號狀態。"""
    wmap = tsmc_weights or DEFAULT_TSMC_WEIGHTS
    v2_cfg = resolve_v2_config(state)
    soft_warn = float(v2_cfg["tsmc_soft_warning_pct"])
    orange_warn = float(TSMC_ORANGE_WARNING_PCT)

    holdings_dict = state.get("holdings") or {}
    if isinstance(holdings_dict, list):
        holdings_iter = [(h.get("ticker"), h) for h in holdings_dict if isinstance(h, dict) and h.get("ticker")]
    else:
        holdings_iter = list(holdings_dict.items())

    tot = state.get("totals") or {}
    mv_sum = sum(float(h.get("market_value_twd") or 0.0) for _c, h in holdings_iter)
    nav = float(tot.get("total_nav_twd") or 0.0)
    if nav <= 0:
        nav = float(state.get("cash_twd") or 0.0) + mv_sum
    if nav <= 0:
        nav = float(state.get("initial_capital_twd") or INITIAL_CAPITAL_TWD)

    breakdown = []
    total_pct = 0.0
    total_twd = 0.0
    for code, h in holdings_iter:
        t_code = str(code or h.get("ticker") or "").upper()
        w_tsmc = float(wmap.get(t_code, 0.0))
        mv = float(h.get("market_value_twd") or 0.0)
        if mv > 0 and nav > 0:
            h_weight = (mv / nav) * 100.0
        else:
            h_weight = float(h.get("weight_pct") or 0.0)
            mv = nav * (h_weight / 100.0)
        contrib_pct = h_weight * w_tsmc
        contrib_twd = mv * w_tsmc
        total_pct += contrib_pct
        total_twd += contrib_twd
        if contrib_pct > 0.005:
            breakdown.append({
                "ticker": t_code,
                "name": h.get("name") or t_code,
                "holding_weight_pct": round(h_weight, 2),
                "tsmc_weight_in_holding_pct": round(w_tsmc * 100.0, 2),
                "contribution_pct": round(contrib_pct, 2),
                "exposure_twd": round(contrib_twd, 2),
            })

    breakdown.sort(key=lambda x: x["contribution_pct"], reverse=True)
    pct_rounded = round(total_pct, 2)
    if pct_rounded >= orange_warn:
        level = "orange"
        level_label = "橘燈建議覆核"
    elif pct_rounded >= soft_warn:
        level = "yellow"
        level_label = "黃燈軟警戒"
    else:
        level = "normal"
        level_label = "正常"

    return {
        "tsmc_lookthrough_pct": pct_rounded,
        "tsmc_lookthrough_twd": round(total_twd, 2),
        "soft_warning_pct": soft_warn,
        "orange_warning_pct": orange_warn,
        "warning_level": level,
        "warning_label": level_label,
        "breakdown": breakdown,
    }


def compute_v2_portfolio_diagnostics(
    state,
    regime_inputs=None,
    taiex_series=None,
    data_json_path=DEFAULT_DATA_JSON_PATH,
):
    """
    計算模擬投組 v2 完整即時診斷結構（供前端面板、決策簡報與每週覆核使用）：
    含 v2_config、三大類彈性區間與當前權重、Regime 動態目標重心、穿透式 2330 明細與 BFI82U shadow 欄位。
    """
    v2_cfg = resolve_v2_config(state)
    bands = BAND_PROFILES[v2_cfg["band_profile"]]

    if regime_inputs is None:
        regime_inputs = collect_regime_inputs(
            conn=None,
            data_json_path=data_json_path,
            taiex_series=taiex_series,
        )

    etf_c = (regime_inputs or {}).get("etf_closes") or {}
    sig = compute_regime_signal_from_series(
        taiex_closes=(regime_inputs or {}).get("taiex_closes"),
        vix_val=(regime_inputs or {}).get("vix"),
        dgs10_vals=(regime_inputs or {}).get("dgs10_series"),
        mcap_closes=etf_c.get("0050"),
        semi_closes=etf_c.get("0052"),
        hdiv_closes=etf_c.get("00713"),
        foreign_flows_5d=(regime_inputs or {}).get("foreign_flows_5d"),
        include_foreign_flow=False,  # 實盤嚴格採 BFI82U shadow mode
    )
    eff_r, eff_s, regime_label = apply_regime_tilt(
        sig["regime_score"], sig["semi_tilt"], v2_cfg["regime_tilt"]
    )
    cat_targets = compute_dynamic_target_weights(eff_r, eff_s, bands)

    # 計算三大類現行市值與權重
    holdings_dict = state.get("holdings") or {}
    holdings_vals = list(holdings_dict.values()) if isinstance(holdings_dict, dict) else list(holdings_dict)
    tot = state.get("totals") or {}
    cash_twd = float(state.get("cash_twd") or 0.0)
    mv_total = sum(float(h.get("market_value_twd") or 0.0) for h in holdings_vals)
    nav = float(tot.get("total_nav_twd") or 0.0)
    if nav <= 0:
        nav = cash_twd + mv_total
    if nav <= 0:
        nav = float(state.get("initial_capital_twd") or INITIAL_CAPITAL_TWD)

    cat_mv = {"market_cap": 0.0, "semi_core": 0.0, "high_div": 0.0}
    other_mv = 0.0
    for h in holdings_vals:
        mv = float(h.get("market_value_twd") or 0.0)
        if mv <= 0 and float(h.get("weight_pct") or 0.0) > 0:
            mv = nav * (float(h["weight_pct"]) / 100.0)
        cat = classify_v2_category(h.get("ticker"))
        if cat:
            cat_mv[cat] += mv
        else:
            other_mv += mv

    cat_meta = (
        ("market_cap", "市值型核心", list(MARKET_CAP_TICKERS), "0050"),
        ("semi_core", "半導體核心", list(SEMI_CORE_TICKERS), "0052"),
        ("high_div", "高股息防禦", list(HIGH_DIVIDEND_TICKERS), "00713"),
    )
    categories = {}
    for key, label, tickers, primary_buy in cat_meta:
        lo, mid, hi = bands[key]
        cur_pct = round((cat_mv[key] / nav) * 100.0, 2) if nav > 0 else 0.0
        tgt_pct = round(float(cat_targets[key]), 2)
        categories[key] = {
            "key": key,
            "label": label,
            "tickers": tickers,
            "primary_buy": primary_buy,
            "min_pct": lo,
            "neutral_pct": mid,
            "max_pct": hi,
            "current_pct": cur_pct,
            "target_pct": tgt_pct,
            "drift_pct": round(cur_pct - tgt_pct, 2),
            "market_value_twd": round(cat_mv[key], 2),
            "within_band": lo <= cur_pct <= hi,
        }

    tsmc_detail = compute_tsmc_lookthrough_detail(state)
    return {
        "v2_config": v2_cfg,
        "band_profile": v2_cfg["band_profile"],
        "categories": categories,
        "cash_twd": round(cash_twd, 2),
        "cash_pct": round((cash_twd / nav) * 100.0, 2) if nav > 0 else 100.0,
        "other_mv_twd": round(other_mv, 2),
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
    }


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
            "horizon": "長天期（數季至數年），彈性滿倉動態輪動與股息零股再投入",
            "core_universe": list(CORE_UNIVERSE),
            "market_cap_tickers": list(MARKET_CAP_TICKERS),
            "semi_core_tickers": list(SEMI_CORE_TICKERS),
            "high_dividend_tickers": list(HIGH_DIVIDEND_TICKERS),
            "excluded_tickers": sorted(EXCLUDED_TICKERS),
            "dividend_rule": "高股息除息與可用現金達門檻即以零股優先投入欠配分類至 100% 滿倉",
            "v2_config": copy.deepcopy(DEFAULT_V2_CONFIG),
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
    """執行盤後對帳與除息入帳後，打包精簡 JSON 供 AI 經理或量化引擎判讀。"""
    res = mark_to_market_from_db(conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path)
    snap = res["snapshot"]
    state = res["state"]
    raw_logs = read_trade_logs(log_path)
    trade_dates = [
        to_iso_date(r.get("date"))
        for r in raw_logs
        if str(r.get("action") or "").upper() in ("BUY", "SELL") and to_iso_date(r.get("date"))
    ]
    last_trade_date = max(trade_dates) if trade_dates else None
    rebal_dates = [
        to_iso_date(r.get("date"))
        for r in raw_logs
        if str(r.get("action") or "").upper() == "SELL" and to_iso_date(r.get("date"))
    ]
    last_rebalance_date = max(rebal_dates) if rebal_dates else None
    regime_inputs = snap.get("regime_inputs") or {}
    taiex_dates = regime_inputs.get("taiex_dates") or []
    as_of = snap["as_of_date"]
    if last_rebalance_date:
        if taiex_dates:
            td_since_rebal = sum(1 for d in taiex_dates if last_rebalance_date < d <= as_of)
            if td_since_rebal == 0 and as_of > last_rebalance_date:
                td_since_rebal = business_days_between(parse_date(last_rebalance_date), parse_date(as_of))
        else:
            td_since_rebal = business_days_between(parse_date(last_rebalance_date), parse_date(as_of))
    else:
        td_since_rebal = 999

    v2_diag = compute_v2_portfolio_diagnostics(
        state,
        regime_inputs=regime_inputs,
        data_json_path=data_json_path,
    )
    policy_out = copy.deepcopy(state.get("policy") or {})
    policy_out["v2_config"] = v2_diag["v2_config"]
    return {
        "as_of_date": as_of,
        "already_decided_today": state.get("last_decision_date") == as_of,
        "last_trade_date": last_trade_date,
        "last_rebalance_date": last_rebalance_date,
        "trading_days_since_rebalance": td_since_rebal,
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
            "fee_config": state.get("fee_config") or dict(DEFAULT_FEE_CONFIG),
        },
        "market_index": snap["market_index"],
        "institutional_flows_5d": snap["institutional_flows_5d"],
        "tracked_assets": snap["tracked_assets"],
        "macro_highlights": snap["macro_highlights"],
        "regime_inputs": regime_inputs,
        "rebalance_alerts": compute_risk_and_guardrails(state, {"portfolio_nav": [], "benchmark_0050_nav": []})["rebalance_alerts"],
        "policy": policy_out,
        "v2_config": v2_diag["v2_config"],
        "v2_diagnostics": v2_diag,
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
    """計算模擬投組 MDD、年化波動度、夏普值、穿透式 2330 曝險，以及依 v2/v1 模式區分之護欄提示。"""
    p_navs = (curve or {}).get("portfolio_nav") or []
    b_navs = (curve or {}).get("benchmark_0050_nav") or []
    p_mdd = _nav_mdd_pct(p_navs)
    b_mdd = _nav_mdd_pct(b_navs)
    p_vol, p_sharpe = _nav_vol_and_sharpe(p_navs)
    _b_vol, b_sharpe = _nav_vol_and_sharpe(b_navs)

    v2_cfg = resolve_v2_config(state)
    mode = v2_cfg["mode"]
    is_v2 = (mode == "v2_flexible_full")
    bands = BAND_PROFILES[v2_cfg["band_profile"]]
    mcap_band_max = float(bands["market_cap"][2])

    holdings = list((state.get("holdings") or {}).values())
    max_holding = max(holdings, key=lambda h: float(h.get("weight_pct") or 0.0), default=None)
    max_weight_pct = round(float(max_holding.get("weight_pct") or 0.0), 2) if max_holding else 0.0
    max_weight_ticker = max_holding.get("ticker") if max_holding else None
    nav = float((state.get("totals") or {}).get("total_nav_twd") or state.get("initial_capital_twd") or INITIAL_CAPITAL_TWD)
    cash_twd = float(state.get("cash_twd") or 0.0)
    cash_weight_pct = round(cash_twd / nav * 100.0, 2) if nav > 0 else 100.0

    tsmc_detail = compute_tsmc_lookthrough_detail(state)
    tsmc_pct = tsmc_detail["tsmc_lookthrough_pct"]
    soft_warn_pct = tsmc_detail["soft_warning_pct"]
    orange_warn_pct = tsmc_detail["orange_warning_pct"]

    alerts = []
    if is_v2:
        # v2 滿倉模式：大盤市值型 ETF (0050/006208) 於目標區間內不再誤觸 35% 單檔紅燈
        for h in sorted(holdings, key=lambda x: float(x.get("weight_pct") or 0.0), reverse=True):
            code = str(h.get("ticker") or "").upper()
            w = float(h.get("weight_pct") or 0.0)
            if code in MARKET_CAP_TICKERS:
                if w > mcap_band_max:
                    alerts.append({
                        "code": "HIGH_CONCENTRATION",
                        "level": "warn",
                        "message": f"市值型 ETF {code} 權重達 {w:.1f}%（超過 {v2_cfg['band_profile']} 區間上限 {mcap_band_max:.1f}%），建議依紀律評估換股調整。",
                    })
                    break
            elif w > 35.0:
                alerts.append({
                    "code": "HIGH_CONCENTRATION",
                    "level": "warn",
                    "message": f"單一持股 {code} 權重達 {w:.1f}%（超過 35% 集中度警戒線），建議評估分批再平衡。",
                })
                break

        # 穿透式台積電 (2330) 軟警戒（純警戒不強迫砍倉）
        if tsmc_pct >= orange_warn_pct:
            alerts.append({
                "code": "TSMC_LOOKTHROUGH_ORANGE",
                "level": "orange",
                "message": f"穿透式台積電 (2330) 總曝險達 {tsmc_pct:.1f}%（達 {orange_warn_pct:.1f}% 橘燈建議覆核線），建議覆核半導體與市值核心配置（不強迫砍倉）。",
            })
        elif tsmc_pct >= soft_warn_pct:
            alerts.append({
                "code": "TSMC_LOOKTHROUGH_WARN",
                "level": "warn",
                "message": f"穿透式台積電 (2330) 總曝險達 {tsmc_pct:.1f}%（達 {soft_warn_pct:.1f}% 黃燈軟警戒線），持續留意單一權值集中度（不強迫砍倉）。",
            })

        div_thr = float(v2_cfg["dividend_reinvest_threshold_twd"])
        if cash_twd >= div_thr:
            alerts.append({
                "code": "PENDING_DIVIDEND_REINVEST",
                "level": "info",
                "message": f"可用現金／股息已達 NT$ {cash_twd:,.0f}（達 NT$ {div_thr:,.0f} 零股門檻），將優先投入欠配分類至 100% 滿倉。",
            })
        # v2_flexible_full 滿倉模式下故意移除 LOW_CASH_BUFFER 假警報
    else:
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
        "policy_mode": mode,
        "sample_days": len(p_navs),
        "portfolio_mdd_pct": p_mdd,
        "benchmark_0050_mdd_pct": b_mdd,
        "portfolio_vol_pct": p_vol,
        "portfolio_sharpe": p_sharpe,
        "benchmark_0050_sharpe": b_sharpe,
        "max_weight_pct": max_weight_pct,
        "max_weight_ticker": max_weight_ticker,
        "cash_weight_pct": cash_weight_pct,
        "tsmc_lookthrough_pct": tsmc_pct,
        "tsmc_lookthrough_twd": tsmc_detail["tsmc_lookthrough_twd"],
        "tsmc_soft_warning_pct": soft_warn_pct,
        "tsmc_orange_warning_pct": orange_warn_pct,
        "tsmc_warning_level": tsmc_detail["warning_level"],
        "tsmc_warning_label": tsmc_detail["warning_label"],
        "tsmc_lookthrough_breakdown": tsmc_detail["breakdown"],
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
    tsmc_detail = compute_tsmc_lookthrough_detail(state)
    v2_cfg = resolve_v2_config(state)
    return "\n".join([
        f"### 【台股長天期模擬投組盤後簡報｜{as_of}】",
        f"- **目前總資產與累積報酬率**：NT$ {nav:,.0f}（累積報酬 `{ret:+.2f}%`｜可用現金 NT$ {state.get('cash_twd', 0):,.0f}｜累積已領股息 NT$ {tot.get('total_dividends_twd', 0):,.0f}）",
        f"- **與同期買進持有 0050 對照**：0050 含息基準淨值 NT$ {b_nav:,.0f}（`{b_ret:+.2f}%`）｜投組超額報酬 `{alpha:+.2f}%`",
        f"- **今日操作與理由**：`{state.get('last_action') or '尚未執行'}` — {state.get('last_reason') or '尚未記錄今日決策'}",
        f"- **目前持股明細**：{hold_txt}",
        f"- **後續觀察重點與風險提示**：留意美股半導體 ETF（SMH）與美債殖利率變化、外資期現貨籌碼（BFI82U shadow 觀察）延續性、穿透式台積電曝險 {tsmc_detail['tsmc_lookthrough_pct']:.1f}%（{tsmc_detail['warning_label']}），以及可用現金／股息達 NT$ {v2_cfg['dividend_reinvest_threshold_twd']:,} 之零股再投入節奏。",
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
        v2_diag = compute_v2_portfolio_diagnostics(state, taiex_series=taiex_series, data_json_path=data_json_path)
        return {
            "available": False,
            "state": state,
            "logs": [],
            "curve": empty_curve,
            "taiex_series": taiex_series,
            "risk_metrics": compute_risk_and_guardrails(state, empty_curve),
            "v2_config": v2_diag["v2_config"],
            "v2_diagnostics": v2_diag,
        }

    with open(state_path, "r", encoding="utf-8") as f:
        state = json.load(f)
    # 舊 state 若缺 policy.v2_config，僅於記憶體補齊預設值（不主動改寫檔案）
    state.setdefault("policy", {})
    state["policy"]["v2_config"] = resolve_v2_config(state)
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

    v2_diag = compute_v2_portfolio_diagnostics(state, taiex_series=taiex_series, data_json_path=data_json_path)
    return {
        "available": True,
        "state": state,
        "logs": list(reversed(raw_logs)),
        "curve": curve,
        "taiex_series": taiex_series,
        "risk_metrics": compute_risk_and_guardrails(state, curve),
        "v2_config": v2_diag["v2_config"],
        "v2_diagnostics": v2_diag,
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
    """從環境變數（INPUT_*）組裝單筆手動決策或 Policy 更新，供 GitHub Actions 安全接收 workflow_dispatch 參數。"""
    e = os.environ if env is None else env
    action = str(e.get("INPUT_ACTION") or "HOLD").strip().upper()
    if action == "UPDATE_POLICY":
        raw_policy = str(e.get("INPUT_POLICY_JSON") or "").strip()
        policy_file = str(e.get("INPUT_POLICY_FILE") or "").strip()
        if not raw_policy and policy_file and os.path.exists(policy_file):
            with open(policy_file, "r", encoding="utf-8") as pf:
                raw_policy = pf.read().strip()
        if not raw_policy:
            raise InvalidPolicyError("UPDATE_POLICY 必須提供非空的 INPUT_POLICY_JSON")
        try:
            policy_obj = json.loads(raw_policy)
        except json.JSONDecodeError as exc:
            raise InvalidPolicyError(f"INPUT_POLICY_JSON 不是合法 JSON：{exc}") from exc
        validated = validate_v2_policy_update(policy_obj)
        return {
            "action": "UPDATE_POLICY",
            "policy_update": policy_obj,
            "validated_policy": validated,
            "reason": str(e.get("INPUT_REASON") or "網頁更新模擬投組 v2 Policy 設定").strip(),
        }, False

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
    ap.add_argument("--apply-env", action="store_true", help="由環境變數 INPUT_* 讀取決策或 UPDATE_POLICY 並寫入帳本與 docs/data.json")
    ap.add_argument("--update-policy", metavar="PATH_OR_JSON", help="驗證並更新 portfolio_state.json['policy']['v2_config']")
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

    if args.update_policy:
        raw = args.update_policy.strip()
        if os.path.exists(raw):
            with open(raw, "r", encoding="utf-8") as f:
                policy_obj = json.load(f)
        else:
            policy_obj = json.loads(raw)
        state = load_or_init_state(state_path=args.state_path, log_path=args.log_path)
        new_state = update_policy_v2_config(state, policy_obj)
        save_state(new_state, args.state_path)
        if args.state_path == DEFAULT_STATE_PATH:
            sync_data_json(state_path=args.state_path, log_path=args.log_path)
        rm = compute_risk_and_guardrails(new_state, {"portfolio_nav": [], "benchmark_0050_nav": []})
        print(json.dumps({
            "status": "ok",
            "action": "UPDATE_POLICY",
            "v2_config": new_state["policy"]["v2_config"],
            "risk_metrics": rm,
        }, ensure_ascii=False))
        return

    if args.apply_env:
        decision, env_force = decision_from_env()
        if decision.get("action") == "UPDATE_POLICY":
            state = load_or_init_state(state_path=args.state_path, log_path=args.log_path)
            new_state = update_policy_v2_config(state, decision["policy_update"])
            save_state(new_state, args.state_path)
            if args.state_path == DEFAULT_STATE_PATH:
                sync_data_json(state_path=args.state_path, log_path=args.log_path)
            rm = compute_risk_and_guardrails(new_state, {"portfolio_nav": [], "benchmark_0050_nav": []})
            summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
            if summary_path:
                cfg_s = json.dumps(new_state["policy"]["v2_config"], ensure_ascii=False)
                with open(summary_path, "a", encoding="utf-8") as sf:
                    sf.write(f"\n### 模擬投組 v2 Policy 已更新\n- 設定：`{cfg_s}`\n- 穿透式 2330 曝險：`{rm['tsmc_lookthrough_pct']:.1f}%`（{rm['tsmc_warning_label']}）\n")
            print(json.dumps({
                "status": "ok",
                "action": "UPDATE_POLICY",
                "v2_config": new_state["policy"]["v2_config"],
                "risk_metrics": rm,
            }, ensure_ascii=False))
            return

        res = mark_to_market_from_db(state_path=args.state_path, log_path=args.log_path)
        snap = res["snapshot"]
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
