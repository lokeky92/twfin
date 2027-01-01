"""長天期模擬投資組合引擎與雲端 AI 決策模組測試 (全離線)"""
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
        state = {
            "initial_capital_twd": 1_000_000.0,
            "cash_twd": 50_000.0,
            "pending_high_div_cash_twd": 12_500.0,
            "totals": {"total_nav_twd": 1_020_000.0},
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

    def _base_brief(self, cash=697_742.0, pending_div=0.0, holdings=None, last_trade_date="2026-12-10", taiex_chg=0.44):
        hs = holdings if holdings is not None else [
            {"ticker": "0050", "name": "元大台灣50", "shares": 2000, "last_price": 90.0, "market_value_twd": 180_000.0, "weight_pct": 18.07, "unrealized_pnl_pct": -1.29},
            {"ticker": "00713", "name": "元大台灣高息低波", "shares": 2000, "last_price": 59.1, "market_value_twd": 118_200.0, "weight_pct": 11.87, "unrealized_pnl_pct": -1.42},
        ]
        mv = sum(h["market_value_twd"] for h in hs)
        nav = cash + mv
        return {
            "as_of_date": "2026-12-18",
            "last_trade_date": last_trade_date,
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


if __name__ == "__main__":
    unittest.main()
