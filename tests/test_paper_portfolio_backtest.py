"""模擬投組 v2 零未來資料 Walk-Forward 回測引擎測試（全離線、可重現）"""
import contextlib
import copy
from datetime import date, timedelta
import io
import json
import math
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import paper_portfolio as pp  # noqa: E402
import paper_portfolio_backtest as ppb  # noqa: E402


def _make_weekdays(start_iso, n_days):
    out = []
    cur = date.fromisoformat(start_iso)
    while len(out) < n_days:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _build_synthetic_dataset(n_days=160, include_split=True):
    """
    建立確定性合成多資產資料集：
    - 前半段多頭（VIX 低、加權走高、0052 強於 0050）
    - 中段回檔防禦（VIX 飆升、美債殖利率跳升、成長股回落、00713 抗跌）
    - 後半段復甦（VIX 回落、0050 / 0052 反彈）
    - 可選於第 90 個交易日模擬 0050 1 拆 4（含 3 日停牌），並含多筆除息事件。
    """
    dates = _make_weekdays("2025-01-02", n_days)
    prices = {c: {} for c in ("0050", "006208", "0052", "2330", "00891", "00713", "0056", "00878", "00919")}
    taiex = {}
    vix = {}
    dgs10 = {}
    flows = {}

    split_idx = 90
    suspend_indices = {87, 88, 89} if include_split else set()
    split_date = dates[split_idx] if include_split else None

    p = {
        "0050": 180.0,
        "006208": 110.0,
        "0052": 190.0,
        "2330": 1000.0,
        "00891": 18.0,
        "00713": 54.0,
        "0056": 38.0,
        "00878": 22.5,
        "00919": 23.0,
    }
    tx = 22000.0

    for i, d in enumerate(dates):
        # 區間景氣循環：0..64 偏多、65..104 偏空防禦、105..end 復甦偏多
        if i < 65:
            r_mkt = 0.0022 + 0.003 * math.sin(i * 0.25)
            r_semi = r_mkt * 1.25
            r_hdiv = 0.0008 + 0.0012 * math.cos(i * 0.2)
            vix_v = 14.0 + 1.5 * math.sin(i * 0.2)
            y10_v = 4.05 + 0.05 * math.sin(i * 0.15)
            flow_v = 12.0
        elif i < 105:
            r_mkt = -0.0038 + 0.004 * math.sin(i * 0.35)
            r_semi = r_mkt * 1.35
            r_hdiv = -0.0005 + 0.001 * math.cos(i * 0.3)
            vix_v = 29.5 + 3.0 * math.sin(i * 0.25)
            y10_v = 4.85 + 0.08 * math.sin(i * 0.2)
            flow_v = -22.0
        else:
            r_mkt = 0.0030 + 0.0025 * math.sin(i * 0.22)
            r_semi = r_mkt * 1.30
            r_hdiv = 0.0010 + 0.001 * math.cos(i * 0.22)
            vix_v = 15.0 + 1.2 * math.cos(i * 0.2)
            y10_v = 4.10 - 0.04 * math.sin(i * 0.15)
            flow_v = 16.0

        if i > 0:
            tx = round(tx * (1.0 + r_mkt), 2)
            p["0050"] = round(p["0050"] * (1.0 + r_mkt), 2)
            p["006208"] = round(p["006208"] * (1.0 + r_mkt * 0.99), 2)
            p["0052"] = round(p["0052"] * (1.0 + r_semi), 2)
            p["2330"] = round(p["2330"] * (1.0 + r_semi * 1.05), 2)
            p["00891"] = round(p["00891"] * (1.0 + r_semi * 0.9), 2)
            p["00713"] = round(p["00713"] * (1.0 + r_hdiv), 2)
            p["0056"] = round(p["0056"] * (1.0 + r_hdiv * 1.1), 2)
            p["00878"] = round(p["00878"] * (1.0 + r_hdiv * 1.05), 2)
            p["00919"] = round(p["00919"] * (1.0 + r_hdiv * 1.08), 2)

        taiex[d] = tx
        vix[d] = round(vix_v, 2)
        dgs10[d] = round(y10_v, 3)
        flows[d] = flow_v

        for code, val in p.items():
            if code == "0050" and i in suspend_indices:
                continue  # 停牌無報價
            if code == "0050" and include_split and i >= split_idx:
                prices[code][d] = round(val / 4.0, 2)
            else:
                prices[code][d] = val

    raw_divs = [
        ("0050", 35, 2.5),
        ("00713", 45, 1.4),
        ("0056", 50, 1.0),
        ("0052", 70, 3.0),
        ("00713", 110, 1.4),
        ("0056", 115, 1.0),
        ("0050", 125, 0.65),  # 分割後每單位配息
    ]
    dividends = [(c, dates[idx], amt) for c, idx, amt in raw_divs if idx < n_days]
    splits = [("0050", split_date, 4.0)] if (include_split and split_idx < n_days) else []

    return ppb.BacktestDataset(
        prices=prices,
        taiex=taiex,
        dividends=dividends,
        splits=splits,
        macro={"VIXCLS": vix, "DGS10": dgs10},
        foreign_flows=flows,
    ), dates


class TestZeroLookaheadInvariance(unittest.TestCase):
    """零未來資料不變性測試：竄改第 t 日之後所有未來資料，直到第 t 日的決策、成交、權重與淨值皆完全一致。"""

    def _perturb_strictly_after(self, ds, cutoff_date, future_split_date):
        mod = copy.deepcopy(ds)
        for code, pmap in mod.prices.items():
            for d in list(pmap.keys()):
                if d > cutoff_date:
                    pmap[d] = round(pmap[d] * (4.5 if code in ("0050", "0052") else 0.15), 2)
        for d in list(mod.taiex.keys()):
            if d > cutoff_date:
                mod.taiex[d] = round(mod.taiex[d] * 0.25, 2)
        for sid, mmap in mod.macro.items():
            for d in list(mmap.keys()):
                if d > cutoff_date:
                    mmap[d] = 95.0 if sid == "VIXCLS" else 14.5
        for d in list(mod.foreign_flows.keys()):
            if d > cutoff_date:
                mod.foreign_flows[d] = -500.0
        # 竄改未來股息與追加假未來分割
        mod.dividends = [ev for ev in mod.dividends if ev[1] <= cutoff_date]
        mod.dividends.append(("0050", future_split_date, 50.0))
        mod.dividends.append(("00713", future_split_date, 25.0))
        mod.splits.append(("0052", future_split_date, 10.0))
        return mod

    def test_invariance_before_and_after_split_across_all_strategies(self):
        ds, dates = _build_synthetic_dataset(n_days=160, include_split=True)
        start_d = dates[25]
        pol = ppb.V2PolicyConfig(cooldown_trading_days=10, min_trade_amount_twd=20_000.0, min_drift_pct=3.0)

        for cutoff_idx in (75, 115):
            cutoff_d = dates[cutoff_idx]
            future_d = dates[cutoff_idx + 5]
            ds_perturbed = self._perturb_strictly_after(ds, cutoff_d, future_d)

            base_comp = ppb.run_comparison(ds, v2_policy=pol, start_date=start_d)
            pert_comp = ppb.run_comparison(ds_perturbed, v2_policy=pol, start_date=start_d)

            for strat_key in ("baseline_a", "baseline_b", "candidate_v2"):
                orig_daily = [r for r in base_comp[strat_key]["daily"] if r["date"] <= cutoff_d]
                pert_daily = [r for r in pert_comp[strat_key]["daily"] if r["date"] <= cutoff_d]
                self.assertEqual(orig_daily, pert_daily, f"{strat_key} 於 cutoff={cutoff_d} 日以前淨值/權重受未來資料影響")

                orig_trades = [t for t in base_comp[strat_key]["trades"] if t["date"] <= cutoff_d]
                pert_trades = [t for t in pert_comp[strat_key]["trades"] if t["date"] <= cutoff_d]
                self.assertEqual(orig_trades, pert_trades, f"{strat_key} 於 cutoff={cutoff_d} 日以前成交明細受未來資料影響")

    def test_same_day_price_cannot_leak_into_signal_or_target_weights(self):
        """即使竄改第 t 日當天的收盤價與總經，第 t 日的 regime_score 與目標權重仍完全不變（嚴格 < d_t）。"""
        ds, dates = _build_synthetic_dataset(n_days=120, include_split=False)
        target_d = dates[80]
        ds_same_day_mod = copy.deepcopy(ds)
        for code in ds_same_day_mod.prices:
            ds_same_day_mod.prices[code][target_d] = 9999.0
        ds_same_day_mod.taiex[target_d] = 100.0
        ds_same_day_mod.macro["VIXCLS"][target_d] = 88.0
        ds_same_day_mod.macro["DGS10"][target_d] = 12.0
        ds_same_day_mod.foreign_flows[target_d] = -999.0

        pit1 = ppb._PointInTimeIndex(ds)
        pit2 = ppb._PointInTimeIndex(ds_same_day_mod)
        pol = ppb.V2PolicyConfig()

        sig1 = ppb.compute_regime_signal(pit1, target_d, policy=pol)
        sig2 = ppb.compute_regime_signal(pit2, target_d, policy=pol)
        self.assertEqual(sig1, sig2)

        w1 = ppb.compute_dynamic_target_weights(sig1["regime_score"], sig1["semi_tilt"], pol.resolved_bands())
        w2 = ppb.compute_dynamic_target_weights(sig2["regime_score"], sig2["semi_tilt"], pol.resolved_bands())
        self.assertEqual(w1, w2)


class TestSplitAndDividendAccounting(unittest.TestCase):
    def test_split_preserves_nav_and_blocks_trades_during_suspension(self):
        ds, dates = _build_synthetic_dataset(n_days=130, include_split=True)
        # 停牌日為 index 87, 88, 89；分割恢復日為 index 90
        suspend_dates = {dates[87], dates[88], dates[89]}
        pre_split_d = dates[86]
        split_d = dates[90]

        res_a = ppb.run_baseline_a(ds, start_date=dates[25])
        daily_by_d = {r["date"]: r for r in res_a["daily"]}

        # 0050 停牌期間不可有任何 0050 成交
        for tr in res_a["trades"]:
            if tr["ticker"] == "0050":
                self.assertNotIn(tr["date"], suspend_dates)

        # 分割當日淨值不應出現 -75% 假性暴跌（應維持合理單日波動範圍內）
        nav_pre = daily_by_d[pre_split_d]["nav"]
        nav_post = daily_by_d[split_d]["nav"]
        rel_jump = abs(nav_post / nav_pre - 1.0)
        self.assertLess(rel_jump, 0.10, f"分割造成異常淨值跳動：{nav_pre} -> {nav_post}")

        # 確認 Candidate v2 亦無假性淨值暴跌
        res_v2 = ppb.run_candidate_v2(ds, start_date=dates[25])
        v2_by_d = {r["date"]: r for r in res_v2["daily"]}
        self.assertLess(abs(v2_by_d[split_d]["nav"] / v2_by_d[pre_split_d]["nav"] - 1.0), 0.10)

    def test_detect_unrecorded_splits(self):
        ds, dates = _build_synthetic_dataset(n_days=100, include_split=True)
        anomalies_unreg = ppb.detect_unrecorded_splits(ds.prices, known_splits=())
        self.assertEqual(len(anomalies_unreg), 1)
        self.assertEqual(anomalies_unreg[0][0], "0050")
        self.assertEqual(anomalies_unreg[0][3], dates[90])

        anomalies_reg = ppb.detect_unrecorded_splits(ds.prices, known_splits=ds.splits)
        self.assertEqual(anomalies_reg, [])

    def test_trade_costs_match_paper_portfolio_formula(self):
        ds, dates = _build_synthetic_dataset(n_days=140, include_split=False)
        pol = ppb.V2PolicyConfig(cooldown_trading_days=10, min_trade_amount_twd=20_000.0, min_drift_pct=3.0)
        res = ppb.run_candidate_v2(ds, policy=pol, start_date=dates[25])
        self.assertGreater(len(res["trades"]), 3)
        for tr in res["trades"]:
            exp_fee, exp_tax = pp.calc_trade_costs(tr["action"], tr["ticker"], tr["gross_amount"])
            self.assertEqual(tr["fee"], exp_fee)
            self.assertEqual(tr["tax"], exp_tax)


class TestCandidateV2Mechanics(unittest.TestCase):
    def test_mutually_exclusive_categories_fix_0052_overlap(self):
        s_mc = set(ppb.V2_MARKET_CAP_TICKERS)
        s_sc = set(ppb.V2_SEMI_CORE_TICKERS)
        s_hd = set(ppb.V2_HIGH_DIV_TICKERS)
        self.assertIn("0052", s_sc)
        self.assertNotIn("0052", s_mc)
        self.assertEqual(s_mc & s_sc, set())
        self.assertEqual(s_mc & s_hd, set())
        self.assertEqual(s_sc & s_hd, set())

    def test_dynamic_target_weights_respect_bands_and_sum_to_100(self):
        for profile, bands in ppb.BAND_PROFILES.items():
            for reg in (-1.0, -0.5, 0.0, 0.5, 1.0):
                for st in (-1.0, 0.0, 1.0):
                    w = ppb.compute_dynamic_target_weights(reg, st, bands)
                    self.assertAlmostEqual(sum(w.values()), 100.0, places=3, msg=f"{profile} reg={reg} st={st}")
                    for cat, (lo, _mid, hi) in bands.items():
                        self.assertGreaterEqual(w[cat], lo - 1e-4)
                        self.assertLessEqual(w[cat], hi + 1e-4)

            # 防禦期應拉高高股息權重而非退回現金
            w_bull = ppb.compute_dynamic_target_weights(1.0, 0.5, bands)
            w_bear = ppb.compute_dynamic_target_weights(-1.0, -0.5, bands)
            self.assertGreater(w_bear["high_div"], w_bull["high_div"])

    def test_full_investment_same_day_swap_cooldown_and_tsmc_exposure(self):
        ds, dates = _build_synthetic_dataset(n_days=160, include_split=False)
        pol = ppb.V2PolicyConfig(
            cooldown_trading_days=10,
            min_trade_amount_twd=25_000.0,
            min_drift_pct=3.5,
            dividend_reinvest_threshold_twd=2_000.0,
            tsmc_soft_warning_pct=42.0,
        )
        res = ppb.run_candidate_v2(ds, policy=pol, start_date=dates[25])
        s = res["summary"]

        # 滿倉運作：平均現金比重極低（遠低於 Baseline B 的 ~20%）
        self.assertLess(s["avg_cash_pct"], 1.5)
        self.assertGreater(s["rebalance_days"], 0)
        self.assertGreater(s["div_reinvest_days"], 0)
        self.assertGreater(s["tsmc_exposure_peak_pct"], 30.0)
        self.assertGreaterEqual(s["tsmc_soft_warning_days"], 1)
        self.assertGreaterEqual(s["tsmc_soft_warning_episodes"], 1)

        # 驗證換倉日同日先賣後買，且換倉間隔 >= cooldown_trading_days
        date_to_idx = {r["date"]: i for i, r in enumerate(res["daily"])}
        rebal_by_day = {}
        for tr in res["trades"]:
            if tr["tag"] == "rebalance":
                rebal_by_day.setdefault(tr["date"], []).append(tr)
        rebal_dates = sorted(rebal_by_day.keys())
        for d in rebal_dates:
            acts = [t["action"] for t in rebal_by_day[d]]
            self.assertEqual(acts[0], "SELL", f"{d} 同日換股應先賣超配再買欠配")
            self.assertIn("BUY", acts, f"{d} 同日換股應當日買進欠配")
        for i in range(1, len(rebal_dates)):
            gap = date_to_idx[rebal_dates[i]] - date_to_idx[rebal_dates[i - 1]]
            self.assertGreaterEqual(gap, pol.cooldown_trading_days)

    def test_baseline_b_keeps_cash_buffer(self):
        ds, dates = _build_synthetic_dataset(n_days=140, include_split=False)
        res_b = ppb.run_baseline_b(ds, start_date=dates[25])
        # Baseline B 具備 20% 現金底線，平均現金應顯著高於 Candidate v2
        self.assertGreater(res_b["summary"]["avg_cash_pct"], 15.0)
        self.assertGreater(res_b["summary"]["trade_count"], 0)

    def test_ledger_blocks_excluded_tickers_and_enforces_ex_date_eligibility(self):
        ledger = ppb._SimLedger(initial_capital=100_000.0)
        with self.assertRaises(ValueError):
            ledger.execute_order("2025-02-03", "BUY", "00406A", 100, 15.0)
        with self.assertRaises(ValueError):
            ledger.execute_order("2025-02-03", "BUY", "00631L", 10, 200.0)

        # 除息日當天首次買進不應領取當日股息；前一日已持有則可領取
        ledger.execute_order("2025-02-03", "BUY", "0050", 100, 100.0)
        same_day_divs = ledger.apply_dividends_for_day("2025-02-03", [("0050", "2025-02-03", 2.0)])
        self.assertEqual(same_day_divs, [])
        next_day_divs = ledger.apply_dividends_for_day("2025-02-04", [("0050", "2025-02-04", 2.0)])
        self.assertEqual(len(next_day_divs), 1)
        self.assertEqual(next_day_divs[0]["amount_twd"], 200.0)

    def test_no_warmup_day0_graceful_neutral_entry_and_infeasible_band_guard(self):
        ds, dates = _build_synthetic_dataset(n_days=40, include_split=False)
        res = ppb.run_candidate_v2(ds, start_date=dates[0])
        self.assertEqual(res["daily"][0]["regime_score"], 0.0)
        self.assertEqual(res["daily"][0]["target_weights"], {"market_cap": 47.5, "semi_core": 22.5, "high_div": 30.0})
        self.assertLess(res["daily"][0]["cash_pct"], 1.0)

        with self.assertRaises(ValueError):
            ppb.project_weights_to_bands(
                {"market_cap": 50.0, "semi_core": 30.0, "high_div": 20.0},
                {"market_cap": (50.0, 55.0, 60.0), "semi_core": (30.0, 35.0, 40.0), "high_div": (30.0, 35.0, 40.0)},
            )


class TestComparisonSensitivityAndCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="twfin_bt_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sensitivity_suite_and_cli_roundtrip(self):
        ds, dates = _build_synthetic_dataset(n_days=140, include_split=True)
        cache_path = os.path.join(self.tmp, "cache.json")
        json_out = os.path.join(self.tmp, "out.json")
        md_out = os.path.join(self.tmp, "out.md")

        cache_payload = {
            "prices": {c: {d: [px, 1_000_000, px * 1_000_000] for d, px in pmap.items()} for c, pmap in ds.prices.items()},
            "taiex": ds.taiex,
            "dividends": [list(ev) for ev in ds.dividends],
            "fred": ds.macro,
            "foreign_flows": ds.foreign_flows,
        }
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(cache_payload, f)

        # 載入並使用客製 splits 跑完整比較與敏感度分析
        loaded = ppb.load_dataset_from_cache(cache_path, splits=ds.splits)
        comp = ppb.run_comparison(loaded, start_date=dates[25])
        sens = ppb.run_sensitivity_suite(loaded, start_date=dates[25])
        self.assertEqual(len(sens["cooldown_days"]), 4)
        self.assertEqual(len(sens["rebalance_threshold"]), 3)
        self.assertEqual(len(sens["dividend_reinvest_threshold"]), 4)
        self.assertEqual(len(sens["band_width"]), 3)

        md = ppb.format_comparison_markdown(comp, sensitivity=sens)
        self.assertIn("Baseline A", md)
        self.assertIn("Baseline B", md)
        self.assertIn("Candidate v2", md)
        self.assertIn("冷卻期敏感度", md)

        # CLI 端到端測試（不帶未登錄 split 的無分割資料）
        ds_ns, dates_ns = _build_synthetic_dataset(n_days=90, include_split=False)
        cache_ns = os.path.join(self.tmp, "cache_ns.json")
        with open(cache_ns, "w", encoding="utf-8") as f:
            json.dump({
                "prices": {c: {d: [px, 1_000_000, px * 1_000_000] for d, px in pmap.items()} for c, pmap in ds_ns.prices.items()},
                "taiex": ds_ns.taiex,
                "dividends": [list(ev) for ev in ds_ns.dividends],
                "fred": ds_ns.macro,
            }, f)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = ppb.main(["--cache", cache_ns, "--start", dates_ns[20], "--sensitivity", "--json-out", json_out, "--md-out", md_out])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(json_out))
        self.assertTrue(os.path.exists(md_out))
        with open(json_out, "r", encoding="utf-8") as f:
            out_data = json.load(f)
        self.assertIn("candidate_v2", out_data["comparison"])
        self.assertEqual(out_data["anomalies"], [])


if __name__ == "__main__":
    unittest.main()
