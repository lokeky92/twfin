"""長天期模擬投資組合引擎與雲端 AI 決策模組測試 (全離線)"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import paper_portfolio as pp  # noqa: E402
import paper_portfolio_ai as pp_ai  # noqa: E402


class TestCostAndPolicy(unittest.TestCase):
    def test_commission_discount_and_min_fee(self):
        # 100,000 * 0.001425 * 0.6 = 85.5 -> round 86
        fee, tax = pp.calc_trade_costs("BUY", "0050", 100_000)
        self.assertEqual((fee, tax), (86, 0))
        # 零股小額交易最低手續費 1 元
        fee_odd, tax_odd = pp.calc_trade_costs("BUY", "2330", 500)
        self.assertEqual((fee_odd, tax_odd), (1, 0))

    def test_sell_tax_etf_vs_stock(self):
        fee_e, tax_e = pp.calc_trade_costs("SELL", "0050", 100_000)
        self.assertEqual(fee_e, 86)
        self.assertEqual(tax_e, 100)  # ETF 0.1%
        fee_s, tax_s = pp.calc_trade_costs("SELL", "2330", 100_000)
        self.assertEqual(fee_s, 86)
        self.assertEqual(tax_s, 300)  # 個股 0.3%

    def test_excluded_tickers_guardrail(self):
        for code, name, lev in [
            ("00406A", "某主動Covered Call", False),
            ("00400A", "主動國泰動能高息", False),
            ("00631L", "元大台灣50正2", True),
            ("00999A", "新主動型ETF", False),
            ("00632R", "台灣50反1", False),
            ("00888", "某主動高息掩護性買權", False),
        ]:
            blocked, msg = pp.is_excluded_ticker(code, name=name, is_leveraged=lev)
            self.assertTrue(blocked, f"{code} 應被攔截")
            self.assertTrue(len(msg) > 0)

        for ok_code, ok_name in [("0050", "元大台灣50"), ("0052", "富邦科技"), ("2330", "台積電"), ("00878", "國泰永續高股息")]:
            blocked, _ = pp.is_excluded_ticker(ok_code, name=ok_name, is_leveraged=False)
            self.assertFalse(blocked, f"{ok_code} 不應被攔截")


class TestLedgerOperations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="twfin_pp_")
        self.state_path = os.path.join(self.tmp, "portfolio_state.json")
        self.log_path = os.path.join(self.tmp, "trade_log.csv")
        self.prices = {"0050": 100.0, "00878": 25.0, "2330": 1000.0, "00406A": 15.0}
        self.names = {"0050": "元大台灣50", "00878": "國泰永續高股息", "2330": "台積電", "00406A": "主動CoveredCall"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_init_and_csv_header(self):
        state = pp.load_or_init_state(self.state_path, self.log_path)
        self.assertEqual(state["cash_twd"], 1_000_000.0)
        self.assertEqual(state["holdings"], {})
        self.assertTrue(os.path.exists(self.log_path))
        self.assertEqual(pp.read_trade_logs(self.log_path), [])

    def test_buy_weighted_avg_and_sell_realized_pnl(self):
        state = pp.load_or_init_state(self.state_path, self.log_path)
        # Day 1: 買進 2330 200 股 @ 1000 (gross 200,000, fee 171)
        s1, rows1 = pp.validate_and_apply_decision(
            state,
            {"trade_date": "2026-12-01", "action": "BUY", "orders": [{"action": "BUY", "ticker": "2330", "shares": 200}], "reason": "長線建倉台積電"},
            self.prices,
            self.names,
        )
        self.assertEqual(s1["cash_twd"], 1_000_000.0 - 200_000.0 - 171)
        self.assertEqual(s1["holdings"]["2330"]["shares"], 200)
        self.assertAlmostEqual(s1["holdings"]["2330"]["avg_cost"], 200_171 / 200, places=3)
        self.assertEqual(rows1[0]["fee"], 171)
        self.assertEqual(rows1[0]["tax"], 0)

        # Day 2: 加碼 2330 100 股 @ 1100 (gross 110,000, fee 94)
        prices2 = {**self.prices, "2330": 1100.0, "0050": 102.0}
        s2, _ = pp.validate_and_apply_decision(
            s1,
            {"trade_date": "2026-12-02", "action": "BUY", "orders": [{"action": "BUY", "ticker": "2330", "shares": 100}], "reason": "分批加碼"},
            prices2,
            self.names,
        )
        self.assertEqual(s2["holdings"]["2330"]["shares"], 300)
        expected_avg = (200_171 + 110_094) / 300
        self.assertAlmostEqual(s2["holdings"]["2330"]["avg_cost"], expected_avg, places=2)

        # Day 3: 全部賣出 300 股 @ 1200 (gross 360,000, fee 308, tax 1080)
        prices3 = {**self.prices, "2330": 1200.0, "0050": 103.0}
        s3, rows3 = pp.validate_and_apply_decision(
            s2,
            {"trade_date": "2026-12-03", "action": "SELL", "orders": [{"action": "SELL", "ticker": "2330", "shares": 300}], "reason": "獲利了結"},
            prices3,
            self.names,
        )
        self.assertNotIn("2330", s3["holdings"])
        self.assertEqual(rows3[0]["fee"], 308)
        self.assertEqual(rows3[0]["tax"], 1080)
        self.assertAlmostEqual(s3["totals"]["realized_pnl_twd"], (360_000 - 308 - 1080) - expected_avg * 300, delta=5.0)

    def test_guardrails_cash_oversell_excluded_idempotent_and_reason_len(self):
        state = pp.load_or_init_state(self.state_path, self.log_path)
        with self.assertRaises(pp.PolicyViolationError):
            pp.validate_and_apply_decision(
                state,
                {"trade_date": "2026-12-01", "orders": [{"action": "BUY", "ticker": "00406A", "shares": 1000}], "reason": "測試"},
                self.prices,
                self.names,
            )
        with self.assertRaises(pp.InsufficientCashError):
            pp.validate_and_apply_decision(
                state,
                {"trade_date": "2026-12-01", "orders": [{"action": "BUY", "ticker": "0050", "shares": 11000}], "reason": "超買"},
                self.prices,
                self.names,
            )
        with self.assertRaises(pp.InsufficientSharesError):
            pp.validate_and_apply_decision(
                state,
                {"trade_date": "2026-12-01", "orders": [{"action": "SELL", "ticker": "0050", "shares": 100}], "reason": "空賣"},
                self.prices,
                self.names,
            )
        with self.assertRaises(pp.InvalidDecisionError):
            pp.validate_and_apply_decision(
                state,
                {"trade_date": "2026-12-01", "orders": [{"action": "BUY", "ticker": "0050", "shares": 100, "price": 50.0}], "reason": "偏離價格"},
                self.prices,
                self.names,
            )

        long_reason = "長" * 150
        s1, rows1 = pp.validate_and_apply_decision(
            state,
            {"trade_date": "2026-12-01", "action": "HOLD", "orders": [], "reason": long_reason},
            self.prices,
            self.names,
        )
        self.assertLessEqual(len(rows1[0]["reason"]), 100)
        with self.assertRaises(pp.AlreadyDecidedError):
            pp.validate_and_apply_decision(
                s1,
                {"trade_date": "2026-12-01", "action": "HOLD", "orders": [], "reason": "重複"},
                self.prices,
                self.names,
            )

    def test_dividends_credit_cash_and_reinvest_0050_benchmark(self):
        state = pp.load_or_init_state(self.state_path, self.log_path)
        s1, _ = pp.validate_and_apply_decision(
            state,
            {"trade_date": "2026-12-01", "orders": [{"action": "BUY", "ticker": "00878", "shares": 4000}], "reason": "建立高股息現金流"},
            self.prices,
            self.names,
        )
        cash_before = s1["cash_twd"]
        bench_shares_before = s1["benchmark_0050"]["shares"]

        events = [("00878", "2026-12-05", 0.5), ("0050", "2026-12-05", 1.0)]
        s2, applied = pp.apply_dividends(s1, events, self.prices, "2026-12-05")
        self.assertEqual(len(applied), 1)
        self.assertEqual(s2["cash_twd"], cash_before + 2000.0)
        self.assertEqual(s2["pending_high_div_cash_twd"], 2000.0)
        self.assertGreater(s2["benchmark_0050"]["shares"], bench_shares_before)

        # 重複執行不重複入帳
        s2_dup, applied_dup = pp.apply_dividends(s2, events, self.prices, "2026-12-05")
        self.assertEqual(applied_dup, [])
        self.assertEqual(s2_dup["cash_twd"], s2["cash_twd"])

        # 再投入市值型 0050 應扣除 pending_high_div_cash_twd
        s3, _ = pp.validate_and_apply_decision(
            s2,
            {"trade_date": "2026-12-08", "orders": [{"action": "BUY", "ticker": "0050", "shares": 30}], "reason": "股息再投入 0050"},
            self.prices,
            self.names,
        )
        self.assertEqual(s3["pending_high_div_cash_twd"], 0.0)


class TestCloudAIManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="twfin_pp_ai_")
        self.state_path = os.path.join(self.tmp, "portfolio_state.json")
        self.log_path = os.path.join(self.tmp, "trade_log.csv")
        self.data_json_path = os.path.join(self.tmp, "data.json")
        with open(self.data_json_path, "w", encoding="utf-8") as f:
            json.dump({
                "etf_center": {"etfs": [
                    {"etf_code": "0050", "etf_name": "元大台灣50", "listing_market": "TW", "trade_date": "2026-12-10", "close_price": 91.1, "is_leveraged_or_inverse": 0},
                    {"etf_code": "00406A", "etf_name": "主動高息", "listing_market": "TW", "trade_date": "2026-12-10", "close_price": 15.0, "is_leveraged_or_inverse": 0},
                ]},
                "live_indices": [{"index_name": "發行量加權股價指數", "trade_date": "2026-12-10", "close_index": 38000.0, "change_pct": 0.5}],
                "institutional_flows": [],
                "macro_latest": [],
            }, f, ensure_ascii=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_skips_when_no_token(self):
        saved = {k: os.environ.pop(k, None) for k in ("GITHUB_MODELS_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY")}
        try:
            res = pp_ai.run_daily_ai_manager(
                state_path=self.state_path, log_path=self.log_path, data_json_path=self.data_json_path, api_key=""
            )
            self.assertEqual(res["status"], "skipped_no_token")
            self.assertTrue(os.path.exists(self.state_path))
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_parse_rss_headlines_dedup_and_safe(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss><channel>
          <item><title><![CDATA[台積電 <b>2奈米</b> 動能強]]></title><pubDate>Fri, 18 Dec 2026</pubDate></item>
          <item><title>台積電 2奈米 動能強</title><pubDate>Fri, 18 Dec 2026</pubDate></item>
          <item><title>費半強彈 美債殖利率回落</title><pubDate>Fri, 18 Dec 2026</pubDate></item>
        </channel></rss>"""
        items = pp_ai.parse_rss_headlines(xml, max_items=6)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "台積電 2奈米 動能強")
        self.assertEqual(pp_ai.parse_rss_headlines("<not-valid-xml"), [])

    def test_github_models_fallback_chain_on_429(self):
        import io
        import urllib.error

        tried = []

        def fake_opener(req, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            tried.append(payload["model"])
            self.assertEqual(req.get_header("Authorization"), "Bearer test-gh-token")
            if payload["model"] == "openai/gpt-4.1":
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
            return json.dumps({
                "choices": [{"message": {"content": '{"trade_date":"2026-12-10","action":"HOLD","orders":[],"reason":"測試降級成功"}'}}]
            })

        text, used = pp_ai.call_github_models_api("test prompt", "test-gh-token", opener=fake_opener)
        self.assertEqual(tried, ["openai/gpt-4.1", "openai/gpt-4o-mini"])
        self.assertEqual(used, "openai/gpt-4o-mini")
        self.assertIn("HOLD", text)

    def test_applies_valid_ai_response_and_idempotent(self):
        def fake_ai_ok(prompt, key):
            self.assertIn("台積電法說會報喜", prompt)
            return '```json\n{"trade_date": "2026-12-10", "action": "BUY", "orders": [{"action": "BUY", "ticker": "0050", "shares": 1000}], "reason": "建立 0050 核心底倉", "briefing_md": "OK"}\n```', "openai/gpt-4.1"

        res = pp_ai.run_daily_ai_manager(
            state_path=self.state_path,
            log_path=self.log_path,
            data_json_path=self.data_json_path,
            api_key="dummy-key",
            ai_caller=fake_ai_ok,
            news_fetcher=lambda: [{"title": "台積電法說會報喜", "pub_date": "2026-12-10"}],
        )
        self.assertEqual(res["status"], "applied")
        self.assertEqual(res["model"], "openai/gpt-4.1")
        self.assertEqual(res["news_count"], 1)
        self.assertEqual(res["action"], "BUY")
        logs = pp.read_trade_logs(self.log_path)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["ticker"], "0050")

        # 同一天再次呼叫應冪等略過
        res2 = pp_ai.run_daily_ai_manager(
            state_path=self.state_path,
            log_path=self.log_path,
            data_json_path=self.data_json_path,
            api_key="dummy-key",
            ai_caller=fake_ai_ok,
            news_fetcher=lambda: [],
        )
        self.assertEqual(res2["status"], "already_decided")

    def test_invalid_ai_output_and_blacklist_fail_safe(self):
        res = pp_ai.run_daily_ai_manager(
            state_path=self.state_path,
            log_path=self.log_path,
            data_json_path=self.data_json_path,
            api_key="dummy-key",
            ai_caller=lambda p, k: ("not valid json at all", "openai/gpt-4.1"),
            news_fetcher=lambda: [],
        )
        self.assertEqual(res["status"], "failed_safe")

        res_blk = pp_ai.run_daily_ai_manager(
            state_path=self.state_path,
            log_path=self.log_path,
            data_json_path=self.data_json_path,
            api_key="dummy-key",
            ai_caller=lambda p, k: ('{"trade_date":"2026-12-10","action":"BUY","orders":[{"action":"BUY","ticker":"00406A","shares":1000}],"reason":"試圖買入黑名單"}', "openai/gpt-4.1"),
            news_fetcher=lambda: [],
        )
        self.assertEqual(res_blk["status"], "failed_safe")
        self.assertIn("PolicyViolationError", res_blk["error"])

    def test_sync_data_json_preserves_existing_keys(self):
        pp.load_or_init_state(self.state_path, self.log_path)
        ok = pp.sync_data_json(state_path=self.state_path, log_path=self.log_path, data_json_path=self.data_json_path)
        self.assertTrue(ok)
        with open(self.data_json_path, "r", encoding="utf-8") as f:
            updated = json.load(f)
        self.assertIn("etf_center", updated)
        self.assertIn("paper_portfolio", updated)
        self.assertEqual(updated["paper_portfolio"]["state"]["cash_twd"], 1_000_000.0)

    def test_sync_data_json_matches_export_standalone_compact_format(self):
        """sync_data_json() 必須與 export_standalone.serialize_data() 使用一致的精簡單行 JSON 格式。"""
        from export_standalone import serialize_data

        pp.load_or_init_state(self.state_path, self.log_path)
        ok = pp.sync_data_json(state_path=self.state_path, log_path=self.log_path, data_json_path=self.data_json_path)
        self.assertTrue(ok)
        with open(self.data_json_path, "r", encoding="utf-8") as f:
            raw_text = f.read()
        parsed = json.loads(raw_text)
        self.assertEqual(raw_text, serialize_data(parsed))
        self.assertEqual(raw_text.count("\n"), 1)
        self.assertNotIn("\n ", raw_text)
        self.assertTrue(raw_text.endswith("\n"))

    def test_decision_from_env_and_apply_env(self):
        dec, force = pp.decision_from_env({
            "INPUT_TRADE_DATE": "2026-12-10",
            "INPUT_ACTION": "BUY",
            "INPUT_TICKER": "0050",
            "INPUT_SHARES": "500",
            "INPUT_REASON": "環境變數手動買進測試",
            "INPUT_FORCE": "true",
        })
        self.assertTrue(force)
        self.assertEqual(dec["orders"][0], {"action": "BUY", "ticker": "0050", "shares": 500})

        with self.assertRaises(pp.InvalidDecisionError):
            pp.decision_from_env({"INPUT_ACTION": "BUY", "INPUT_TICKER": "0050", "INPUT_SHARES": "abc", "INPUT_REASON": "bad"})

        # 執行 CLI --apply-env 寫入暫存檔
        import subprocess
        env = dict(os.environ)
        env.update({
            "INPUT_TRADE_DATE": "2026-12-10",
            "INPUT_ACTION": "HOLD",
            "INPUT_REASON": "CLI apply-env 續抱驗證",
            "INPUT_FORCE": "false",
        })
        r = subprocess.run(
            [sys.executable, os.path.join(ROOT, "backend", "paper_portfolio.py"),
             "--apply-env", "--source", "web_cloud",
             "--state-path", self.state_path, "--log-path", self.log_path],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual(res["action"], "HOLD")
        logs = pp.read_trade_logs(self.log_path)
        self.assertEqual(logs[0]["decision_source"], "web_cloud")

    def test_collect_taiex_series_and_payload(self):
        with open(self.data_json_path, "r", encoding="utf-8") as f:
            dj = json.load(f)
        dj["live_indices"] = [
            {"index_name": "發行量加權股價指數", "trade_date": "1151209", "close_index": 37900.5},
            {"index_name": "發行量加權股價指數", "trade_date": "2026-12-10", "close_index": 38880.12},
            {"index_name": "臺灣50指數", "trade_date": "1151210", "close_index": 25000.0},
        ]
        with open(self.data_json_path, "w", encoding="utf-8") as f:
            json.dump(dj, f, ensure_ascii=False)
        pp.load_or_init_state(self.state_path, self.log_path)
        payload = pp.load_paper_portfolio_payload(
            state_path=self.state_path, log_path=self.log_path, data_json_path=self.data_json_path
        )
        self.assertIn("taiex_series", payload)
        self.assertGreaterEqual(len(payload["taiex_series"]), 2)
        self.assertIn(["2026-12-09", 37900.5], payload["taiex_series"])
        self.assertIn(["2026-12-10", 38880.12], payload["taiex_series"])

    def test_common_numeric_helpers_and_data_module(self):
        import common
        import paper_portfolio_data as ppd

        self.assertEqual(common.safe_float("1,234.5"), 1234.5)
        self.assertIsNone(common.safe_float("N/A"))
        self.assertEqual(common.safe_float(None, 0.0), 0.0)
        self.assertEqual(common.fmt_signed(3.26, nd=1, unit="%"), "+3.3%")
        self.assertEqual(common.fmt_signed(-1.5, nd=2), "-1.50")
        self.assertEqual(common.fmt_signed(None), "N/A")

        self.assertIs(pp.collect_market_snapshot, ppd.collect_market_snapshot)
        self.assertIs(pp.collect_taiex_series, ppd.collect_taiex_series)

        snap = ppd.collect_market_snapshot(conn=None, data_json_path=self.data_json_path)
        self.assertIn("prices", snap)
        self.assertIn("tracked_assets", snap)

    def test_compute_risk_and_guardrails(self):
        # v1_legacy 路徑：維持既有 35% 單檔、10,000 股息與 10% 現金緩衝護欄
        state = {
            "initial_capital_twd": 1_000_000.0,
            "cash_twd": 50_000.0,
            "pending_high_div_cash_twd": 12_500.0,
            "totals": {"total_nav_twd": 1_020_000.0},
            "policy": {"v2_config": {"mode": "v1_legacy"}},
            "holdings": {
                "0050": {"ticker": "0050", "weight_pct": 60.0},
                "2330": {"ticker": "2330", "weight_pct": 35.1},
            },
        }
        curve = {
            "portfolio_nav": [1_000_000, 1_020_000, 990_000, 980_000, 1_010_000, 1_025_000, 1_030_000],
            "benchmark_0050_nav": [1_000_000, 1_030_000, 960_000, 950_000, 990_000, 1_005_000, 1_010_000],
        }
        rm = pp.compute_risk_and_guardrails(state, curve)
        self.assertEqual(rm["sample_days"], 7)
        self.assertLess(rm["portfolio_mdd_pct"], 0)
        self.assertAlmostEqual(rm["portfolio_mdd_pct"], round((980_000 / 1_020_000 - 1) * 100, 2), places=2)
        self.assertIsNotNone(rm["portfolio_vol_pct"])
        self.assertIsNotNone(rm["portfolio_sharpe"])
        self.assertEqual(rm["max_weight_ticker"], "0050")
        codes = {a["code"] for a in rm["rebalance_alerts"]}
        self.assertIn("HIGH_CONCENTRATION", codes)
        self.assertIn("PENDING_DIVIDEND_REINVEST", codes)
        self.assertIn("LOW_CASH_BUFFER", codes)

    def test_per_order_distinct_reasons_in_trade_log(self):
        state = pp.create_initial_state()
        decision = {
            "trade_date": "2026-12-18",
            "action": "REBALANCE",
            "orders": [
                {"action": "BUY", "ticker": "0050", "shares": 1000, "price": 90.0, "reason": "補強市值型核心底倉"},
                {"action": "BUY", "ticker": "00713", "shares": 1000, "price": 59.1, "reason": "建立高息低波防禦部位"},
            ],
            "reason": "整體分批建倉",
        }
        new_state, rows = pp.validate_and_apply_decision(
            state,
            decision,
            prices_by_ticker={"0050": 90.0, "00713": 59.1},
            names_by_ticker={"0050": "元大台灣50", "00713": "元大台灣高息低波"},
            decision_source="rule_cloud",
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["reason"], "補強市值型核心底倉")
        self.assertEqual(rows[1]["reason"], "建立高息低波防禦部位")
        self.assertEqual(new_state["last_reason"], "整體分批建倉")


class TestRuleBasedPortfolioManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="twfin_pp_rules_")
        self.state_path = os.path.join(self.tmp, "portfolio_state.json")
        self.log_path = os.path.join(self.tmp, "trade_log.csv")
        self.data_json_path = os.path.join(self.tmp, "data.json")
        with open(self.data_json_path, "w", encoding="utf-8") as f:
            json.dump({
                "etf_center": {"etfs": [
                    {"etf_code": "0050", "etf_name": "元大台灣50", "listing_market": "TW", "trade_date": "2026-12-18", "close_price": 90.0, "change_pct": 0.1, "dividend_yield_pct": 1.8, "total_score_a_long_term": 66.0, "total_score_b_short_mid": 48.0, "is_leveraged_or_inverse": 0},
                    {"etf_code": "006208", "etf_name": "富邦台50", "listing_market": "TW", "trade_date": "2026-12-18", "close_price": 202.0, "change_pct": 0.2, "dividend_yield_pct": 4.2, "total_score_a_long_term": 63.0, "total_score_b_short_mid": 41.0, "is_leveraged_or_inverse": 0},
                    {"etf_code": "0052", "etf_name": "富邦科技", "listing_market": "TW", "trade_date": "2026-12-18", "close_price": 52.5, "change_pct": 0.3, "dividend_yield_pct": 2.3, "total_score_a_long_term": 60.0, "total_score_b_short_mid": 35.0, "is_leveraged_or_inverse": 0},
                    {"etf_code": "00713", "etf_name": "元大台灣高息低波", "listing_market": "TW", "trade_date": "2026-12-18", "close_price": 59.1, "change_pct": 0.5, "dividend_yield_pct": 6.4, "total_score_a_long_term": 64.0, "total_score_b_short_mid": 52.0, "is_leveraged_or_inverse": 0},
                    {"etf_code": "00406A", "etf_name": "主動高息", "listing_market": "TW", "trade_date": "2026-12-18", "close_price": 15.0, "change_pct": -5.0, "dividend_yield_pct": 12.0, "total_score_a_long_term": 99.0, "total_score_b_short_mid": 99.0, "is_leveraged_or_inverse": 0},
                    {"etf_code": "00631L", "etf_name": "台灣50正2", "listing_market": "TW", "trade_date": "2026-12-18", "close_price": 250.0, "change_pct": -5.0, "dividend_yield_pct": 0.0, "total_score_a_long_term": 99.0, "total_score_b_short_mid": 99.0, "is_leveraged_or_inverse": 1},
                ]},
                "live_indices": [{"index_name": "發行量加權股價指數", "trade_date": "2026-12-18", "close_index": 38437.38, "change_pct": 0.44}],
                "institutional_flows": [{"period_type": "DAILY", "period_label": "2026-12-18", "foreign_net_billion": 207.7, "total_3insti_billion": 214.7}],
                "macro_latest": [
                    {"metric_code": "US_10Y_YIELD", "metric_name": "美債10Y", "period_covered": "2026-12-16", "cleaned_value": 4.9, "unit": "%"},
                    {"metric_code": "INTL_VIX", "metric_name": "VIX", "period_covered": "2026-12-17", "cleaned_value": 20.38, "unit": "點"},
                ],
            }, f, ensure_ascii=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _base_brief(self, cash=697_742.0, pending_div=0.0, holdings=None, last_trade_date="2026-12-10", taiex_chg=0.44, mode="v1_legacy"):
        hs = holdings if holdings is not None else [
            {"ticker": "0050", "name": "元大台灣50", "shares": 2000, "last_price": 90.0, "market_value_twd": 180_000.0, "weight_pct": 18.07, "unrealized_pnl_pct": -1.29},
            {"ticker": "00713", "name": "元大台灣高息低波", "shares": 2000, "last_price": 59.1, "market_value_twd": 118_200.0, "weight_pct": 11.87, "unrealized_pnl_pct": -1.42},
        ]
        mv = sum(h["market_value_twd"] for h in hs)
        nav = cash + mv
        return {
            "as_of_date": "2026-12-18",
            "last_trade_date": last_trade_date,
            "policy": {"v2_config": {"mode": mode}},
            "portfolio": {
                "cash_twd": cash,
                "pending_high_div_cash_twd": pending_div,
                "holdings": hs,
                "totals": {"total_nav_twd": nav, "cum_return_pct": round((nav / 1_000_000.0 - 1) * 100, 2), "alpha_vs_0050_pct": 0.5},
                "benchmark_0050": {"nav_twd": 990_000.0, "return_pct": -1.0},
            },
            "market_index": {"發行量加權股價指數": {"trade_date": "2026-12-18", "close_index": 38437.38, "change_pct": taiex_chg}},
            "institutional_flows_5d": [{"date": "2026-12-18", "foreign_billion": 207.7, "total_billion": 214.7}],
            "tracked_assets": [
                {"ticker": "0050", "name": "元大台灣50", "asset_type": "ETF", "close_price": 90.0, "change_pct": 0.06, "dividend_yield_pct": 1.78, "score_a": 66.0, "score_b": 48.0},
                {"ticker": "006208", "name": "富邦台50", "asset_type": "ETF", "close_price": 202.0, "change_pct": 0.2, "dividend_yield_pct": 4.2, "score_a": 63.0, "score_b": 41.0},
                {"ticker": "0052", "name": "富邦科技", "asset_type": "ETF", "close_price": 52.5, "change_pct": 0.29, "dividend_yield_pct": 2.28, "score_a": 59.0, "score_b": 32.0},
                {"ticker": "00713", "name": "元大台灣高息低波", "asset_type": "ETF", "close_price": 59.1, "change_pct": 0.6, "dividend_yield_pct": 6.45, "score_a": 64.0, "score_b": 51.0},
                {"ticker": "00406A", "name": "主動高息", "asset_type": "ETF", "close_price": 15.0, "change_pct": -5.0, "dividend_yield_pct": 12.0, "score_a": 99.0, "score_b": 99.0},
                {"ticker": "00631L", "name": "台灣50正2", "asset_type": "ETF", "close_price": 250.0, "change_pct": -5.0, "dividend_yield_pct": 0.0, "score_a": 99.0, "score_b": 99.0},
            ],
            "macro_highlights": [
                {"metric_code": "US_10Y_YIELD", "value": 4.9},
                {"metric_code": "US_FED_RATE_UPPER", "value": 4.25},
                {"metric_code": "INTL_USD_BROAD", "value": 125.37},
                {"metric_code": "INTL_VIX", "value": 20.38},
                {"metric_code": "US_ETF_SMH", "value": 431.04, "change_pct": -1.4, "period": "2026-12-18", "metrics_source": "live", "is_fresh": True},
            ],
            "rebalance_alerts": [],
        }

    def test_rule1_reinvests_pending_dividend_into_market_cap(self):
        import paper_portfolio_rules as ppr

        dec = ppr.evaluate_rule_based_decision(self._base_brief(cash=150_000.0, pending_div=15_000.0, last_trade_date="2026-12-16"))
        self.assertEqual(dec["action"], "BUY")
        self.assertTrue(dec["orders"])
        od = dec["orders"][0]
        self.assertIn(od["ticker"], pp.MARKET_CAP_TICKERS)
        self.assertIn("待再投入", od["reason"])

    def test_rule2_trims_overweight_holding(self):
        import paper_portfolio_rules as ppr

        hs = [{"ticker": "0050", "name": "元大台灣50", "shares": 4500, "last_price": 90.0, "market_value_twd": 405_000.0, "weight_pct": 40.5, "unrealized_pnl_pct": 15.0}]
        dec = ppr.evaluate_rule_based_decision(self._base_brief(cash=595_000.0, holdings=hs, last_trade_date="2026-12-17"))
        self.assertEqual(dec["action"], "SELL")
        self.assertEqual(dec["orders"][0]["ticker"], "0050")
        self.assertIn("超35%上限", dec["orders"][0]["reason"])

    def test_rule3_staged_buy_never_picks_excluded_tickers(self):
        import paper_portfolio_rules as ppr

        dec = ppr.evaluate_rule_based_decision(self._base_brief(cash=697_742.0, last_trade_date="2026-12-10"))
        self.assertEqual(dec["action"], "BUY")
        tickers = {o["ticker"] for o in dec["orders"]}
        self.assertFalse(tickers & pp.EXCLUDED_TICKERS)
        self.assertTrue(dec["orders"][0]["reason"])
        self.assertIn("買進", dec["briefing_md"])

    def test_rule4_hold_during_cooldown(self):
        import paper_portfolio_rules as ppr

        dec = ppr.evaluate_rule_based_decision(self._base_brief(cash=697_742.0, last_trade_date="2026-12-16"))
        self.assertEqual(dec["action"], "HOLD")
        self.assertEqual(dec["orders"], [])
        self.assertIn("冷卻期", dec["reason"])

    def test_run_daily_portfolio_manager_zero_key_and_idempotent(self):
        keys = ("GITHUB_MODELS_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "TWFIN_AI_BASE_URL")
        saved = {k: os.environ.pop(k, None) for k in keys}
        try:
            res = pp_ai.run_daily_portfolio_manager(
                state_path=self.state_path,
                log_path=self.log_path,
                data_json_path=self.data_json_path,
                news_fetcher=lambda: [{"title": "費半守穩萬點", "pub_date": "2026-12-18"}],
            )
            self.assertEqual(res["status"], "applied")
            self.assertEqual(res["model"], "rule_engine_v1")
            self.assertEqual(res["decision_source"], "rule_cloud")
            self.assertTrue(res["reason"])
            logs = pp.read_trade_logs(self.log_path)
            self.assertGreaterEqual(len(logs), 1)
            self.assertEqual(logs[0]["decision_source"], "rule_cloud")

            # 同日重跑應冪等略過
            res2 = pp_ai.run_daily_portfolio_manager(
                state_path=self.state_path,
                log_path=self.log_path,
                data_json_path=self.data_json_path,
                news_fetcher=lambda: [],
            )
            self.assertEqual(res2["status"], "already_decided")
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_rule3_respects_32pct_single_holding_pre_buy_cap(self):
        import paper_portfolio_rules as ppr

        # 0050 已佔 25%（NT$ 250,000），買進上限應被壓在 32% - 25% = 7%（NT$ 70,000）以內
        hs = [
            {"ticker": "0050", "name": "元大台灣50", "shares": 2777, "last_price": 90.0, "market_value_twd": 250_000.0, "weight_pct": 25.0, "unrealized_pnl_pct": 0.0},
            {"ticker": "00713", "name": "元大台灣高息低波", "shares": 3384, "last_price": 59.1, "market_value_twd": 200_000.0, "weight_pct": 20.0, "unrealized_pnl_pct": 0.0},
        ]
        dec = ppr.evaluate_rule_based_decision(self._base_brief(cash=550_000.0, holdings=hs, last_trade_date="2026-12-10"))
        self.assertEqual(dec["action"], "BUY")
        od = dec["orders"][0]
        if od["ticker"] == "0050":
            post_weight = (250_000.0 + od["shares"] * od["price"]) / 1_000_000.0 * 100.0
            self.assertLessEqual(post_weight, 32.01)

    def test_post_trade_briefing_matches_settled_nav_and_cash(self):
        keys = ("GITHUB_MODELS_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "TWFIN_AI_BASE_URL")
        saved = {k: os.environ.pop(k, None) for k in keys}
        try:
            res = pp_ai.run_daily_portfolio_manager(
                state_path=self.state_path,
                log_path=self.log_path,
                data_json_path=self.data_json_path,
                news_fetcher=lambda: [],
            )
            self.assertEqual(res["status"], "applied")
            with open(self.state_path, "r", encoding="utf-8") as f:
                st = json.load(f)
            briefing = st.get("last_briefing_md", "")
            self.assertIn(f"NT$ {st['totals']['total_nav_twd']:,.0f}", briefing)
            self.assertIn(f"NT$ {st['cash_twd']:,.0f}", briefing)
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_tracked_macro_codes_fix_fed_rate_and_migrate_dxy_sox_to_usd_broad_and_smh(self):
        import paper_portfolio_data as ppd
        import paper_portfolio_rules as ppr

        self.assertIn("US_FED_RATE_UPPER", ppd.TRACKED_MACRO_CODES)
        self.assertNotIn("US_FED_RATE", ppd.TRACKED_MACRO_CODES)
        self.assertIn("INTL_USD_BROAD", ppd.TRACKED_MACRO_CODES)
        self.assertNotIn("INTL_SOX_INDEX", ppd.TRACKED_MACRO_CODES)

        # 即時 SMH 簡報顯示 SMH 與 FRED 廣義美元、Fed 上限，不再顯示已停更費半
        dec_live = ppr.evaluate_rule_based_decision(self._base_brief(last_trade_date="2026-12-16"))
        self.assertIn("美股半導體 SMH $431.04", dec_live["briefing_md"])
        self.assertIn("FRED廣義美元(DTWEXBGS) 125.37", dec_live["briefing_md"])
        self.assertIn("Fed上限 4.25%", dec_live["briefing_md"])
        self.assertNotIn("費半 ", dec_live["briefing_md"])

        # SMH 資料過舊時誠實標示，不當作即時依據
        stale_brief = self._base_brief(last_trade_date="2026-12-16")
        stale_brief["macro_highlights"][-1] = {
            "metric_code": "US_ETF_SMH", "value": 431.04, "period": "2026-11-20", "metrics_source": "seed", "is_fresh": False
        }
        dec_stale = ppr.evaluate_rule_based_decision(stale_brief)
        self.assertIn("資料過舊", dec_stale["briefing_md"])
        self.assertNotIn("SMH $431.04", dec_stale["briefing_md"])


class TestV2FlexibleFullPolicyAndEngine(unittest.TestCase):
    """Step 2 彈性滿倉 v2：外置 policy 驗證、無稅費過渡、零現金換股、穿透 2330 護欄與 BFI82U shadow 模式測試"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="twfin_pp_v2_")
        self.state_path = os.path.join(self.tmp, "portfolio_state.json")
        self.log_path = os.path.join(self.tmp, "trade_log.csv")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _v2_assets(self):
        return [
            {"ticker": "0050", "name": "元大台灣50", "asset_type": "ETF", "close_price": 90.9, "change_pct": 0.1, "score_a": 68.0, "score_b": 55.0},
            {"ticker": "006208", "name": "富邦台50", "asset_type": "ETF", "close_price": 202.0, "change_pct": 0.2, "score_a": 65.0, "score_b": 52.0},
            {"ticker": "0052", "name": "富邦科技", "asset_type": "ETF", "close_price": 52.5, "change_pct": 0.3, "score_a": 64.0, "score_b": 54.0},
            {"ticker": "2330", "name": "台積電", "asset_type": "STOCK", "close_price": 2150.0, "change_pct": 0.5, "pe_ratio": 22.0, "rev_yoy_pct": 35.0},
            {"ticker": "00713", "name": "元大台灣高息低波", "asset_type": "ETF", "close_price": 58.35, "change_pct": 0.1, "score_a": 66.0, "score_b": 56.0},
            {"ticker": "0056", "name": "元大高股息", "asset_type": "ETF", "close_price": 45.46, "change_pct": 0.1, "score_a": 61.0, "score_b": 50.0},
            {"ticker": "00406A", "name": "主動高息", "asset_type": "ETF", "close_price": 15.0, "change_pct": -4.0, "score_a": 99.0, "score_b": 99.0},
            {"ticker": "00631L", "name": "台灣50正2", "asset_type": "ETF", "close_price": 250.0, "change_pct": -4.0, "score_a": 99.0, "score_b": 99.0},
        ]

    def test_v2_policy_defaults_legacy_compat_and_strict_validation(self):
        import paper_portfolio_backtest as ppb

        # 分類常數單一來源對齊：0052 專歸 semi_core，不再重複於 MARKET_CAP_TICKERS
        self.assertEqual(pp.MARKET_CAP_TICKERS, ("0050", "006208"))
        self.assertEqual(pp.MARKET_CAP_TICKERS, ppb.V2_MARKET_CAP_TICKERS)
        self.assertEqual(pp.SEMI_CORE_ETF_TICKERS, ppb.V2_SEMI_CORE_TICKERS)
        self.assertNotIn("0052", pp.MARKET_CAP_TICKERS)
        self.assertEqual(pp.classify_v2_category("0052"), "semi_core")
        self.assertEqual(pp.classify_v2_category("2330"), "semi_core")
        self.assertEqual(pp.classify_v2_category("0050"), "market_cap")
        self.assertEqual(pp.classify_v2_category("00713"), "high_div")

        # 舊 state 缺 v2_config 或僅含部分欄位時自動補齊預設值
        legacy_state = {"policy": {"horizon": "old"}, "holdings": {}, "cash_twd": 1_000_000.0}
        resolved = pp.resolve_v2_config(legacy_state)
        self.assertEqual(resolved, pp.DEFAULT_V2_CONFIG)
        partial = pp.resolve_v2_config({"policy": {"v2_config": {"band_profile": "wide"}}})
        self.assertEqual(partial["band_profile"], "wide")
        self.assertEqual(partial["cooldown_trading_days"], 30)
        self.assertEqual(partial["high_div_mix"], {"00713": 0.7, "0056": 0.3})

        # 合法更新通過並保留未變動鍵
        ok = pp.validate_v2_policy_update({
            "band_profile": "narrow",
            "regime_tilt": "defensive",
            "cooldown_trading_days": 45,
            "min_trade_amount_twd": 80000,
            "min_drift_pct": 7.5,
            "dividend_reinvest_threshold_twd": 2000,
            "tsmc_soft_warning_pct": 48.0,
            "high_div_mix": {"00713": 0.65, "0056": 0.35},
            "keep_legacy_2330": True,
        })
        self.assertEqual(ok["band_profile"], "narrow")
        self.assertEqual(ok["cooldown_trading_days"], 45)
        self.assertEqual(ok["high_div_mix"], {"00713": 0.65, "0056": 0.35})

        # 越界、非法列舉、未知欄位、錯誤型別一律拒絕
        bad_cases = [
            {},
            {"unknown_field": 123},
            {"mode": "v3_turbo"},
            {"band_profile": "ultra"},
            {"regime_tilt": "aggressive"},
            {"cooldown_trading_days": 14},
            {"cooldown_trading_days": 61},
            {"cooldown_trading_days": 20.5},
            {"cooldown_trading_days": True},
            {"min_trade_amount_twd": 29999},
            {"min_trade_amount_twd": 120001},
            {"min_drift_pct": 3.9},
            {"min_drift_pct": 10.1},
            {"dividend_reinvest_threshold_twd": 1499},
            {"dividend_reinvest_threshold_twd": 5001},
            {"tsmc_soft_warning_pct": 39.5},
            {"tsmc_soft_warning_pct": 55.5},
            {"high_div_mix": {"00406A": 1.0}},
            {"high_div_mix": {"0050": 1.0}},
            {"high_div_mix": {"00713": 0.6, "0056": 0.6}},
            {"keep_legacy_2330": "yes"},
        ]
        for bad in bad_cases:
            with self.assertRaises(pp.InvalidPolicyError, msg=f"應拒絕非法設定：{bad}"):
                pp.validate_v2_policy_update(bad)

    def test_cli_update_policy_env_preserves_holdings_and_logs(self):
        import subprocess

        state = pp.create_initial_state()
        state["cash_twd"] = 184962.0
        state["holdings"]["2330"] = {
            "ticker": "2330", "name": "台積電", "asset_type": "STOCK", "shares": 80,
            "avg_cost": 2066.7625, "last_price": 2150.0, "first_buy_date": "2026-12-23",
            "market_value_twd": 172000.0, "unrealized_pnl_twd": 6659.0, "unrealized_pnl_pct": 4.03, "weight_pct": 17.03,
        }
        pp.save_state(state, self.state_path)
        pp.ensure_csv_header(self.log_path)

        env = dict(os.environ)
        env.update({
            "INPUT_ACTION": "UPDATE_POLICY",
            "INPUT_POLICY_JSON": json.dumps({"band_profile": "wide", "cooldown_trading_days": 40, "tsmc_soft_warning_pct": 47.0}),
        })
        r = subprocess.run(
            [sys.executable, os.path.join(ROOT, "backend", "paper_portfolio.py"),
             "--apply-env", "--state-path", self.state_path, "--log-path", self.log_path],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["action"], "UPDATE_POLICY")
        self.assertEqual(out["v2_config"]["band_profile"], "wide")
        self.assertEqual(out["v2_config"]["cooldown_trading_days"], 40)

        with open(self.state_path, "r", encoding="utf-8") as f:
            after = json.load(f)
        self.assertEqual(after["holdings"]["2330"]["shares"], 80)
        self.assertEqual(after["cash_twd"], 184962.0)
        self.assertEqual(pp.read_trade_logs(self.log_path), [])  # Policy 更新不寫入成交日誌

    def test_v2_tax_free_transition_keeps_80_2330_and_fills_185k_cash(self):
        import paper_portfolio_rules as ppr

        # 重現現行真實帳本：3900 股 0050 + 2000 股 00713 + 80 股 2330 + 4000 股 0056 + NT$ 184,962 現金
        holdings = {
            "0050": {"ticker": "0050", "name": "元大台灣50", "asset_type": "ETF", "shares": 3900, "avg_cost": 90.6415, "last_price": 90.9, "first_buy_date": "2026-12-10", "market_value_twd": 354510.0, "unrealized_pnl_twd": 1008.15, "unrealized_pnl_pct": 0.29, "weight_pct": 35.1},
            "00713": {"ticker": "00713", "name": "元大台灣高息低波", "asset_type": "ETF", "shares": 2000, "avg_cost": 59.951, "last_price": 58.35, "first_buy_date": "2026-12-10", "market_value_twd": 116700.0, "unrealized_pnl_twd": -3202.0, "unrealized_pnl_pct": -2.67, "weight_pct": 11.55},
            "2330": {"ticker": "2330", "name": "台積電", "asset_type": "STOCK", "shares": 80, "avg_cost": 2066.7625, "last_price": 2150.0, "first_buy_date": "2026-12-23", "market_value_twd": 172000.0, "unrealized_pnl_twd": 6659.0, "unrealized_pnl_pct": 4.03, "weight_pct": 17.03},
            "0056": {"ticker": "0056", "name": "元大高股息", "asset_type": "ETF", "shares": 4000, "avg_cost": 44.6983, "last_price": 45.46, "first_buy_date": "2026-12-28", "market_value_twd": 181840.0, "unrealized_pnl_twd": 3046.8, "unrealized_pnl_pct": 1.7, "weight_pct": 18.0},
        }
        state = pp.create_initial_state()
        state["cash_twd"] = 184962.0
        state["holdings"] = holdings
        state["totals"]["market_value_twd"] = 825050.0
        state["totals"]["total_nav_twd"] = 1010012.0

        brief = {
            "as_of_date": "2027-01-04",
            "last_trade_date": "2026-12-28",
            "trading_days_since_rebalance": 3,
            "policy": {"v2_config": {**pp.DEFAULT_V2_CONFIG, "regime_tilt": "balanced"}},
            "portfolio": {
                "cash_twd": 184962.0,
                "pending_high_div_cash_twd": 2500.0,
                "holdings": list(holdings.values()),
                "totals": state["totals"],
                "benchmark_0050": state["benchmark_0050"],
            },
            "market_index": {"發行量加權股價指數": {"close_index": 38835.0, "change_pct": 0.1}},
            "institutional_flows_5d": [{"date": "2027-01-04", "foreign_billion": -50.0, "total_billion": -40.0}],
            "tracked_assets": self._v2_assets(),
            "macro_highlights": [],
            "rebalance_alerts": [],
        }

        dec = ppr.evaluate_rule_based_decision(brief)
        self.assertEqual(dec["action"], "BUY")
        self.assertTrue(all(o["action"] == "BUY" for o in dec["orders"]))  # 零賣出、無稅費過渡
        bought_tickers = {o["ticker"] for o in dec["orders"]}
        self.assertIn("0050", bought_tickers)  # 補市值核心缺口
        self.assertIn("0052", bought_tickers)  # 新增半導體優先 0052，不買 2330
        self.assertNotIn("2330", bought_tickers)
        self.assertFalse(bought_tickers & pp.EXCLUDED_TICKERS)

        prices = {a["ticker"]: a["close_price"] for a in self._v2_assets()}
        names = {a["ticker"]: a["name"] for a in self._v2_assets()}
        new_state, rows = pp.validate_and_apply_decision(state, dec, prices, names)
        self.assertEqual(new_state["holdings"]["2330"]["shares"], 80)  # 保留 80 股台積電不動
        self.assertEqual(new_state["totals"]["total_tax_paid_twd"], 0)  # 零證交稅
        self.assertLess(new_state["cash_twd"], 500.0)  # ~100% 滿倉

        # 檢驗空手 100 萬首日建倉：高股息依 high_div_mix (00713 70% / 0056 30%) 配置
        empty_brief = {
            **brief,
            "portfolio": {
                "cash_twd": 1_000_000.0,
                "pending_high_div_cash_twd": 0.0,
                "holdings": [],
                "totals": {"total_nav_twd": 1_000_000.0, "cum_return_pct": 0.0, "alpha_vs_0050_pct": 0.0},
                "benchmark_0050": state["benchmark_0050"],
            },
        }
        dec_empty = ppr.evaluate_rule_based_decision(empty_brief)
        by_t = {o["ticker"]: o["shares"] * o["price"] for o in dec_empty["orders"]}
        self.assertIn("00713", by_t)
        self.assertIn("0056", by_t)
        self.assertIn("0052", by_t)
        self.assertIn("0050", by_t)
        hd_total = by_t["00713"] + by_t["0056"]
        self.assertAlmostEqual(by_t["00713"] / hd_total, 0.70, delta=0.03)
        self.assertAlmostEqual(by_t["0056"] / hd_total, 0.30, delta=0.03)

    def test_v2_dividend_reinvest_no_cooldown_and_same_day_zero_cash_rebalance(self):
        import paper_portfolio_rules as ppr

        # 1) 股息／現金 NT$ 3,500 >= 3,000，即使冷卻期僅 3 天也立即零股投入最欠配分類
        hs_near_full = [
            {"ticker": "0050", "name": "元大台灣50", "shares": 5200, "last_price": 90.9, "market_value_twd": 472680.0, "weight_pct": 47.27},
            {"ticker": "0052", "name": "富邦科技", "shares": 4100, "last_price": 52.5, "market_value_twd": 215250.0, "weight_pct": 21.53},
            {"ticker": "00713", "name": "元大台灣高息低波", "shares": 3700, "last_price": 58.35, "market_value_twd": 215895.0, "weight_pct": 21.59},
            {"ticker": "0056", "name": "元大高股息", "shares": 2038, "last_price": 45.46, "market_value_twd": 92647.48, "weight_pct": 9.26},
        ]
        div_brief = {
            "as_of_date": "2027-01-10",
            "trading_days_since_rebalance": 3,
            "policy": {"v2_config": {**pp.DEFAULT_V2_CONFIG, "regime_tilt": "balanced"}},
            "portfolio": {
                "cash_twd": 3527.52,
                "pending_high_div_cash_twd": 3500.0,
                "holdings": hs_near_full,
                "totals": {"total_nav_twd": 1_000_000.0, "cum_return_pct": 0.0, "alpha_vs_0050_pct": 0.0},
                "benchmark_0050": {"nav_twd": 1_000_000.0, "return_pct": 0.0},
            },
            "market_index": {"發行量加權股價指數": {"close_index": 38800.0, "change_pct": 0.0}},
            "institutional_flows_5d": [],
            "tracked_assets": self._v2_assets(),
            "macro_highlights": [],
            "rebalance_alerts": [],
        }
        dec_div = ppr.evaluate_rule_based_decision(div_brief)
        self.assertEqual(dec_div["action"], "BUY")
        self.assertEqual(dec_div["orders"][0]["ticker"], "0052")  # semi_core 缺口最大 (22.5 - 21.53)
        self.assertGreater(dec_div["orders"][0]["shares"], 0)

        # 2) 同日零現金換股（防禦期輪動至高息低波，不退回現金，且保留 2330）
        hs_growth_heavy = [
            {"ticker": "0050", "name": "元大台灣50", "shares": 6600, "last_price": 90.9, "market_value_twd": 599940.0, "weight_pct": 60.0},
            {"ticker": "2330", "name": "台積電", "shares": 80, "last_price": 2150.0, "market_value_twd": 172000.0, "weight_pct": 17.2},
            {"ticker": "0052", "name": "富邦科技", "shares": 1400, "last_price": 52.5, "market_value_twd": 73500.0, "weight_pct": 7.35},
            {"ticker": "00713", "name": "元大台灣高息低波", "shares": 2640, "last_price": 58.35, "market_value_twd": 154044.0, "weight_pct": 15.4},
        ]
        rebal_base = {
            **div_brief,
            "policy": {"v2_config": {**pp.DEFAULT_V2_CONFIG, "regime_tilt": "defensive"}},
            "portfolio": {
                "cash_twd": 516.0,
                "pending_high_div_cash_twd": 0.0,
                "holdings": hs_growth_heavy,
                "totals": {"total_nav_twd": 1_000_000.0, "cum_return_pct": 0.0, "alpha_vs_0050_pct": 0.0},
                "benchmark_0050": {"nav_twd": 1_000_000.0, "return_pct": 0.0},
            },
        }
        # 冷卻期未滿（10 < 30）-> HOLD
        dec_cd = ppr.evaluate_rule_based_decision({**rebal_base, "trading_days_since_rebalance": 10})
        self.assertEqual(dec_cd["action"], "HOLD")
        self.assertIn("冷卻期", dec_cd["reason"])

        # 冷卻期滿（35 >= 30）-> 同日一賣一買零現金換股，輪動至高股息防禦且保留 2330
        dec_rb = ppr.evaluate_rule_based_decision({**rebal_base, "trading_days_since_rebalance": 35})
        self.assertEqual(dec_rb["action"], "REBALANCE")
        sells = [o for o in dec_rb["orders"] if o["action"] == "SELL"]
        buys = [o for o in dec_rb["orders"] if o["action"] == "BUY"]
        self.assertTrue(sells and buys)
        self.assertEqual(dec_rb["orders"][0]["action"], "SELL")  # 先賣後買
        self.assertNotIn("2330", {o["ticker"] for o in sells})  # 不砍既有 2330
        self.assertTrue({o["ticker"] for o in buys} & {"00713", "0056"})  # 防禦期輪動至高息低波

        # 通過確定性帳本守門，且換股後仍維持近 100% 滿倉（不退回現金）
        st_in = pp.create_initial_state()
        st_in["cash_twd"] = 516.0
        st_in["holdings"] = {h["ticker"]: {**h, "asset_type": pp.classify_asset_type(h["ticker"]), "avg_cost": h["last_price"], "first_buy_date": "2026-11-01"} for h in hs_growth_heavy}
        prices = {a["ticker"]: a["close_price"] for a in self._v2_assets()}
        names = {a["ticker"]: a["name"] for a in self._v2_assets()}
        st_out, _rows = pp.validate_and_apply_decision(st_in, dec_rb, prices, names)
        self.assertEqual(st_out["holdings"]["2330"]["shares"], 80)
        self.assertLess(st_out["cash_twd"], 500.0)

    def test_v2_guardrails_tsmc_lookthrough_no_low_cash_and_mcap_band(self):
        # 1) 滿倉 0.5% 現金 + 0050 占 55%（在 standard 30-65% 區間內）：不觸發 LOW_CASH_BUFFER、不誤觸 35% 紅燈
        st_ok = {
            "initial_capital_twd": 1_000_000.0,
            "cash_twd": 5_000.0,
            "totals": {"total_nav_twd": 1_000_000.0},
            "policy": {"v2_config": dict(pp.DEFAULT_V2_CONFIG)},
            "holdings": {
                "0050": {"ticker": "0050", "name": "元大台灣50", "market_value_twd": 550_000.0, "weight_pct": 55.0},
                "0052": {"ticker": "0052", "name": "富邦科技", "market_value_twd": 150_000.0, "weight_pct": 15.0},
                "00713": {"ticker": "00713", "name": "元大台灣高息低波", "market_value_twd": 295_000.0, "weight_pct": 29.5},
            },
        }
        rm_ok = pp.compute_risk_and_guardrails(st_ok, {"portfolio_nav": [], "benchmark_0050_nav": []})
        codes_ok = {a["code"] for a in rm_ok["rebalance_alerts"]}
        self.assertNotIn("LOW_CASH_BUFFER", codes_ok)
        self.assertNotIn("HIGH_CONCENTRATION", codes_ok)
        # 穿透 2330 = 55% * 0.568 + 15% * 0.632 = 31.24 + 9.48 = 40.72% -> 綠燈正常
        self.assertAlmostEqual(rm_ok["tsmc_lookthrough_pct"], 40.72, places=2)
        self.assertEqual(rm_ok["tsmc_warning_level"], "normal")
        self.assertEqual(len(rm_ok["tsmc_lookthrough_breakdown"]), 2)

        # 2) 穿透 2330 >= 45% -> 黃燈軟警戒
        st_yellow = copy.deepcopy(st_ok)
        st_yellow["holdings"]["0050"]["market_value_twd"] = 500_000.0
        st_yellow["holdings"]["0050"]["weight_pct"] = 50.0
        st_yellow["holdings"]["0052"]["market_value_twd"] = 300_000.0
        st_yellow["holdings"]["0052"]["weight_pct"] = 30.0
        st_yellow["holdings"]["00713"]["market_value_twd"] = 195_000.0
        st_yellow["holdings"]["00713"]["weight_pct"] = 19.5
        # 50% * 0.568 + 30% * 0.632 = 28.4 + 18.96 = 47.36% -> 黃燈
        rm_y = pp.compute_risk_and_guardrails(st_yellow, {"portfolio_nav": [], "benchmark_0050_nav": []})
        self.assertEqual(rm_y["tsmc_warning_level"], "yellow")
        self.assertIn("TSMC_LOOKTHROUGH_WARN", {a["code"] for a in rm_y["rebalance_alerts"]})

        # 3) 穿透 2330 >= 52% -> 橘燈建議覆核；0050 超出 standard 65% 上限才觸發 HIGH_CONCENTRATION
        st_orange = copy.deepcopy(st_ok)
        st_orange["holdings"]["0050"]["market_value_twd"] = 660_000.0
        st_orange["holdings"]["0050"]["weight_pct"] = 66.0
        st_orange["holdings"]["2330"] = {"ticker": "2330", "name": "台積電", "market_value_twd": 200_000.0, "weight_pct": 20.0}
        st_orange["holdings"]["0052"]["market_value_twd"] = 0.0
        st_orange["holdings"]["0052"]["weight_pct"] = 0.0
        st_orange["holdings"]["00713"]["market_value_twd"] = 135_000.0
        st_orange["holdings"]["00713"]["weight_pct"] = 13.5
        # 66% * 0.568 + 20% * 1.0 = 57.49% -> 橘燈
        rm_o = pp.compute_risk_and_guardrails(st_orange, {"portfolio_nav": [], "benchmark_0050_nav": []})
        codes_o = {a["code"] for a in rm_o["rebalance_alerts"]}
        self.assertEqual(rm_o["tsmc_warning_level"], "orange")
        self.assertIn("TSMC_LOOKTHROUGH_ORANGE", codes_o)
        self.assertIn("HIGH_CONCENTRATION", codes_o)
        self.assertNotIn("LOW_CASH_BUFFER", codes_o)

    def test_bfi82u_shadow_mode_does_not_shift_weights_and_briefing_uses_smh(self):
        import paper_portfolio_rules as ppr

        base = {
            "as_of_date": "2027-01-05",
            "trading_days_since_rebalance": 5,
            "policy": {"v2_config": dict(pp.DEFAULT_V2_CONFIG)},
            "portfolio": {
                "cash_twd": 500.0,
                "pending_high_div_cash_twd": 0.0,
                "holdings": [
                    {"ticker": "0050", "name": "元大台灣50", "shares": 5200, "last_price": 90.9, "market_value_twd": 472680.0, "weight_pct": 47.3},
                    {"ticker": "0052", "name": "富邦科技", "shares": 4280, "last_price": 52.5, "market_value_twd": 224700.0, "weight_pct": 22.5},
                    {"ticker": "00713", "name": "元大台灣高息低波", "shares": 5170, "last_price": 58.35, "market_value_twd": 301669.5, "weight_pct": 30.2},
                ],
                "totals": {"total_nav_twd": 999549.5, "cum_return_pct": -0.05, "alpha_vs_0050_pct": 0.1},
                "benchmark_0050": {"nav_twd": 998500.0, "return_pct": -0.15},
            },
            "market_index": {"發行量加權股價指數": {"close_index": 38900.0, "change_pct": 0.2}},
            "tracked_assets": self._v2_assets(),
            "macro_highlights": [
                {"metric_code": "INTL_VIX", "value": 16.5},
                {"metric_code": "US_10Y_YIELD", "value": 4.3},
            ],
            "rebalance_alerts": [],
        }

        dec_pos = ppr.evaluate_rule_based_decision({
            **base,
            "institutional_flows_5d": [{"date": "2027-01-05", "foreign_billion": 180.0, "total_billion": 200.0}],
        })
        dec_neg = ppr.evaluate_rule_based_decision({
            **base,
            "institutional_flows_5d": [{"date": "2027-01-05", "foreign_billion": -180.0, "total_billion": -200.0}],
        })

        sh_pos = dec_pos["v2_diagnostics"]["bfi82u_shadow"]
        sh_neg = dec_neg["v2_diagnostics"]["bfi82u_shadow"]
        self.assertFalse(sh_pos["active_in_weights"])
        self.assertFalse(sh_neg["active_in_weights"])
        self.assertEqual(sh_pos["foreign_5d_bil"], 180.0)
        self.assertEqual(sh_neg["foreign_5d_bil"], -180.0)
        self.assertEqual(sh_pos["shadow_score"], 1.0)
        self.assertEqual(sh_neg["shadow_score"], -1.0)
        # BFI82U shadow 絕不改變實盤 Regime 分數與目標權重
        self.assertEqual(
            dec_pos["v2_diagnostics"]["regime"]["effective_regime_score"],
            dec_neg["v2_diagnostics"]["regime"]["effective_regime_score"],
        )
        self.assertEqual(
            dec_pos["v2_diagnostics"]["regime"]["target_weights"],
            dec_neg["v2_diagnostics"]["regime"]["target_weights"],
        )
        self.assertIn("Shadow 觀察", dec_pos["briefing_md"])

        # format_briefing_markdown() 備援文案改用美股半導體 ETF（SMH），不再出現已停更費半 SOX
        md = pp.format_briefing_markdown(pp.create_initial_state())
        self.assertIn("SMH", md)
        self.assertNotIn("SOX", md)
        self.assertNotIn("費半", md)


if __name__ == "__main__":
    unittest.main()
