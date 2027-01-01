"""美股 ETF 正式授權 API（Twelve Data）合規化、優雅降級與過時矛盾欄位清理單元測試（完全離線 mock）。"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, timedelta
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import common  # noqa: E402
import paper_portfolio_ai as ppai  # noqa: E402
import us_etf_live as uel  # noqa: E402


class TestComplianceGuards(unittest.TestCase):
    def test_us_etf_live_contains_no_unofficial_sources_or_browser_ua(self):
        path = os.path.join(ROOT, "backend", "us_etf_live.py")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        low = src.lower()
        for forbidden in ("yahoo", "stooq", "mozilla/", "chrome/", "applewebkit", "safari/"):
            self.assertNotIn(forbidden, low, f"backend/us_etf_live.py 不可包含非官方來源或瀏覽器偽裝：{forbidden}")
        self.assertEqual(uel.USER_AGENT, "twfin-research-bot/1.0")

    def test_backend_http_clients_use_honest_user_agent(self):
        for ua in (common._USER_AGENT, ppai._USER_AGENT, uel.USER_AGENT):
            self.assertNotIn("mozilla", ua.lower())
            self.assertNotIn("chrome", ua.lower())
            self.assertTrue(ua.startswith("twfin-research-bot/"))

    def test_workflow_passes_twelve_data_secret(self):
        wf_path = os.path.join(ROOT, ".github", "workflows", "deploy_and_update.yml")
        with open(wf_path, "r", encoding="utf-8") as f:
            wf = f.read()
        self.assertIn("TWELVE_DATA_API_KEY: ${{ secrets.TWELVE_DATA_API_KEY }}", wf)


class TestTwelveDataParsersAndFetch(unittest.TestCase):
    def test_parse_twelvedata_time_series_sorts_ascending_and_skips_invalid(self):
        payload = {
            "meta": {"symbol": "VOO", "interval": "1day", "currency": "USD"},
            "values": [
                {"datetime": "2026-12-18", "close": "505.25000", "volume": "1200000"},
                {"datetime": "2026-12-17", "close": "0", "volume": "500000"},
                {"datetime": "2026-12-16", "close": "500.00000", "volume": "1000000"},
            ],
            "status": "ok",
        }
        bars = uel.parse_twelvedata_time_series(payload)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0][0], "2026-12-16")
        self.assertEqual(bars[0][1], 500.0)
        self.assertEqual(bars[1][0], "2026-12-18")
        self.assertEqual(bars[1][1], 505.25)
        self.assertAlmostEqual(bars[1][3], 505.25 * 1_200_000, places=2)

    def test_parse_twelvedata_time_series_raises_on_api_error(self):
        err_payload = {
            "code": 429,
            "message": "You have run out of API credits for the current minute.",
            "status": "error",
        }
        with self.assertRaises(uel.TwelveDataAPIError) as ctx:
            uel.parse_twelvedata_time_series(err_payload)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("API credits", ctx.exception.reason)

    def test_parse_twelvedata_dividends_extracts_valid_and_handles_plan_error(self):
        payload = {
            "dividends": [
                {"ex_date": "2026-09-25", "amount": 1.65},
                {"ex_date": "2026-06-25", "amount": 1.60},
            ],
            "status": "ok",
        }
        divs = uel.parse_twelvedata_dividends(payload)
        self.assertEqual(divs, [("2026-06-25", 1.6), ("2026-09-25", 1.65)])
        self.assertEqual(uel.parse_twelvedata_dividends({"status": "error", "code": 403, "message": "upgrade"}), [])

    def test_fetch_twelvedata_symbol_uses_auth_header_and_honest_ua(self):
        captured = {}

        def fake_opener(req, timeout):
            captured["url"] = req.full_url
            captured["ua"] = req.get_header("User-agent")
            captured["auth"] = req.get_header("Authorization")
            return json.dumps(
                {
                    "status": "ok",
                    "values": [
                        {"datetime": "2026-12-17", "close": "512.5", "volume": "200000"},
                        {"datetime": "2026-12-18", "close": "514.0", "volume": "250000"},
                    ],
                }
            )

        bars, divs, src, err = uel.fetch_twelvedata_symbol(
            "VOO", date(2026, 1, 1), date(2026, 12, 18), api_key="secret-demo-key", opener=fake_opener
        )
        self.assertIsNone(err)
        self.assertEqual(src, "twelvedata")
        self.assertEqual(len(bars), 2)
        self.assertEqual(divs, [])
        self.assertTrue(captured["url"].startswith("https://api.twelvedata.com/time_series?"))
        self.assertNotIn("secret-demo-key", captured["url"])
        self.assertEqual(captured["ua"], "twfin-research-bot/1.0")
        self.assertEqual(captured["auth"], "apikey secret-demo-key")

    def test_fetch_twelvedata_missing_key_and_http_errors_diagnose_cleanly(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TWELVE_DATA_API_KEY", None)
            bars, divs, src, err = uel.fetch_twelvedata_symbol("VOO", date(2026, 1, 1), date(2026, 12, 18))
        self.assertEqual((bars, divs, src), ([], [], None))
        self.assertIn("未設定 TWELVE_DATA_API_KEY", err)

        def fail_401(req, timeout):
            body = json.dumps({"code": 401, "message": "Invalid apikey secret-demo-key", "status": "error"}).encode("utf-8")
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(body))

        bars, divs, src, err = uel.fetch_twelvedata_symbol(
            "VOO", date(2026, 1, 1), date(2026, 12, 18), api_key="secret-demo-key", opener=fail_401
        )
        self.assertEqual((bars, divs, src), ([], [], None))
        self.assertIn("HTTP 401", err)
        self.assertNotIn("secret-demo-key", err)

    def test_effective_drag_applies_withholding_tax_only_to_equity_and_reit(self):
        eq_drag = uel.us_effective_drag_pct("股票", 0.03, 0.02, 2.0)
        reit_drag = uel.us_effective_drag_pct("REITs不動產", 0.12, 0.05, 4.0)
        bond_drag = uel.us_effective_drag_pct("債券", 0.15, 0.05, 4.5)
        self.assertAlmostEqual(eq_drag, 0.65, places=3)
        self.assertAlmostEqual(reit_drag, 1.37, places=3)
        self.assertAlmostEqual(bond_drag, 0.20, places=3)


class TestApplyLiveUsEtf(unittest.TestCase):
    def setUp(self):
        import db as _db

        self._db = _db
        self._orig_db_path = _db.DB_PATH
        self.tmp = tempfile.TemporaryDirectory()
        _db.DB_PATH = os.path.join(self.tmp.name, "us_etf_test.db")
        _db.init_database()
        import etf_engine
        from seed_and_engine import seed_and_compute_all

        self._orig_fetch = etf_engine._fetch_json
        etf_engine._fetch_json = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("offline"))
        seed_and_compute_all()
        etf_engine.build_and_compute_etf_center()

    def tearDown(self):
        import etf_engine

        etf_engine._fetch_json = self._orig_fetch
        self._db.DB_PATH = self._orig_db_path
        self.tmp.cleanup()

    def _mock_fetcher(self, symbol, start_date, end_date):
        n = 280
        base_d = end_date - timedelta(days=390)
        bars = []
        d = base_d
        idx = 0
        while len(bars) < n:
            if d.weekday() < 5:
                if symbol == "SOXL":
                    px = round(28.0 + idx * 0.05, 2)
                elif symbol in ("TLT", "LQD", "SGOV"):
                    px = round(95.0 + idx * 0.01, 2)
                else:
                    px = round(420.0 + idx * 0.25, 2)
                bars.append((d.isoformat(), px, 2_000_000, round(px * 2_000_000, 2)))
                idx += 1
            d += timedelta(days=1)
        return bars, [], "twelvedata", None

    def test_missing_api_key_degrades_gracefully_and_cleans_stale_fields(self):
        conn = self._db.get_connection()
        try:
            # 刻意植入過時矛盾的買賣價與備註，確認無金鑰時也會清理而不偽造即時行情
            conn.execute(
                "UPDATE etf_daily_metrics SET bid_price = 238.45, ask_price = 238.55, bid_ask_spread_bps = 4.2, "
                "missing_fields_note = '無缺失(11/20受費半單日重挫-10.67%直接衝擊)' WHERE etf_code = 'SMH'"
            )
            conn.commit()
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TWELVE_DATA_API_KEY", None)
                res = uel.apply_live_us_etf(conn, today=date(2026, 12, 18), fetch_enabled=True)
            self.assertFalse(res["applied"])
            self.assertEqual(res["etfs"], 0)
            self.assertIn("未設定 TWELVE_DATA_API_KEY", res["status"]["TWELVE_DATA"])

            smh = conn.execute(
                "SELECT bid_price, ask_price, bid_ask_spread_bps, missing_fields_note, metrics_source "
                "FROM etf_daily_metrics WHERE etf_code = 'SMH'"
            ).fetchone()
            self.assertIsNone(smh["bid_price"])
            self.assertIsNone(smh["ask_price"])
            self.assertIsNone(smh["bid_ask_spread_bps"])
            self.assertNotIn("11/20", smh["missing_fields_note"])
            self.assertNotIn("費半", smh["missing_fields_note"])
            self.assertEqual(smh["metrics_source"], "seed")

            dss = conn.execute("SELECT status, message FROM data_source_status WHERE source_key = 'us_etf_twelvedata'").fetchone()
            self.assertIsNotNone(dss)
            self.assertEqual(dss["status"], "DEGRADED")
            self.assertIn("[SKIPPED]", dss["message"])
            self.assertIn("TWELVE_DATA_API_KEY", dss["message"])
        finally:
            conn.close()

    def test_http_429_stops_loop_early_with_diagnostic(self):
        calls = []

        def rate_limited_fetcher(symbol, start_date, end_date):
            calls.append(symbol)
            return [], [], None, "HTTP 429 (API credit limit reached)"

        conn = self._db.get_connection()
        try:
            res = uel.apply_live_us_etf(
                conn, today=date(2026, 12, 18), fetch_enabled=True, fetcher=rate_limited_fetcher
            )
            self.assertFalse(res["applied"])
            self.assertEqual(len(calls), 1)
            self.assertIn("HTTP 429", res["status"]["TWELVE_DATA"])
            self.assertIn("HTTP 429", res["errors"][calls[0]])
            dss = conn.execute("SELECT status, message FROM data_source_status WHERE source_key = 'us_etf_twelvedata'").fetchone()
            self.assertIsNotNone(dss)
            self.assertEqual(dss["status"], "FAILED")
            self.assertIn("[ERROR] HTTP 429", dss["message"])
        finally:
            conn.close()

    def test_apply_live_us_etf_updates_all_13_etfs_without_stale_fields(self):
        conn = self._db.get_connection()
        try:
            res = uel.apply_live_us_etf(
                conn, today=date(2026, 12, 18), fetch_enabled=True, fetcher=self._mock_fetcher
            )
            self.assertTrue(res["applied"])
            self.assertEqual(res["etfs"], 13)
            self.assertEqual(res["status"]["TWELVE_DATA"], "OK")
            dss = conn.execute("SELECT status, record_count, message FROM data_source_status WHERE source_key = 'us_etf_twelvedata'").fetchone()
            self.assertIsNotNone(dss)
            self.assertEqual(dss["status"], "OK")
            self.assertEqual(dss["record_count"], 13)
            self.assertIn("HTTP 200", dss["message"])

            us_rows = conn.execute(
                "SELECT m.etf_code, m.as_of_date, d.trade_date, d.bid_price, d.ask_price, d.bid_ask_spread_bps, "
                "d.nav_price, d.primary_net_flow_value, d.return_3y_ann_pct, d.return_5y_ann_pct, "
                "d.twd_adjusted_1y_return_pct, d.weighted_roe_pct, d.missing_fields_note, "
                "s.score_source, s.model_version, d.metrics_source "
                "FROM etf_master m "
                "JOIN etf_dual_scores s ON m.etf_code = s.etf_code "
                "JOIN etf_daily_metrics d ON m.etf_code = d.etf_code "
                "WHERE m.listing_market = 'US'"
            ).fetchall()
            self.assertEqual(len(us_rows), 13)
            for r in us_rows:
                self.assertEqual(r["score_source"], "live")
                self.assertEqual(r["model_version"], "ETF_US_LIVE_v1")
                self.assertEqual(r["metrics_source"], "live")
                self.assertEqual(r["as_of_date"], r["trade_date"])
                self.assertNotEqual(r["as_of_date"], "2026-11-20")
                for null_col in (
                    "bid_price",
                    "ask_price",
                    "bid_ask_spread_bps",
                    "nav_price",
                    "primary_net_flow_value",
                    "return_3y_ann_pct",
                    "return_5y_ann_pct",
                    "twd_adjusted_1y_return_pct",
                    "weighted_roe_pct",
                ):
                    self.assertIsNone(r[null_col], f"{r['etf_code']}.{null_col} 必須為 NULL")
                self.assertIn("Twelve Data", r["missing_fields_note"])
                self.assertNotIn("11/20", r["missing_fields_note"])

            rep_res = uel.apply_live_etf_reports(conn)
            self.assertTrue(rep_res["applied"])
            self.assertEqual(len(rep_res["reports"]), 3)
            for r in conn.execute("SELECT primary_sources FROM etf_research_reports WHERE text_source = 'live'"):
                self.assertNotIn("yahoo", r["primary_sources"].lower())
                self.assertNotIn("stooq", r["primary_sources"].lower())
        finally:
            conn.close()


class TestDocsDataSnapshotIntegrity(unittest.TestCase):
    def test_docs_data_json_cleaned_and_aligned(self):
        path = os.path.join(ROOT, "docs", "data.json")
        if not os.path.isfile(path):
            self.skipTest("docs/data.json not present")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        us_etfs = [e for e in data["etf_center"]["etfs"] if e.get("listing_market") == "US"]
        self.assertEqual(len(us_etfs), 13)
        for e in us_etfs:
            self.assertEqual(e["as_of_date"], e["trade_date"])
            self.assertIsNone(e["bid_price"])
            self.assertIsNone(e["ask_price"])
            self.assertIsNone(e["bid_ask_spread_bps"])
            self.assertNotIn("11/20", e["missing_fields_note"])
            self.assertNotIn("費半", e["missing_fields_note"])

        # TW_TAIEX_INDEX 與 macro_series 同步
        taiex = next(m for m in data["macro_latest"] if m.get("metric_code") == "TW_TAIEX_INDEX")
        self.assertTrue(str(taiex.get("revision_version") or "").startswith("live"))
        self.assertNotEqual(str(taiex.get("fetched_at") or "")[:10], "2026-11-22")
        taiex_series = data["macro_series"]["TW_TAIEX_INDEX"]
        self.assertGreater(len(taiex_series), 1)
        self.assertEqual(taiex_series[-1]["period_covered"], taiex["period_covered"])
        self.assertAlmostEqual(taiex_series[-1]["cleaned_value"], taiex["cleaned_value"], places=2)

        # dq_checks 已由即時邏輯產生，無過時 2026-11-22 / 11/20 假告警
        for chk in data["dq_checks"]:
            self.assertNotEqual(str(chk["check_timestamp"])[:10], "2026-11-22")
            self.assertNotIn("2026-11-20", chk["target_table_or_metric"])
            self.assertNotIn("2026-09", chk["observed_value"])

        # 2026-12-31 官方逐日列存在，外資期貨未平倉須為真實整數或誠實留空 (不可為假字串)
        row_1231 = next(
            (
                r for r in data["institutional_flows"]
                if r.get("period_type") == "DAILY" and r.get("release_date") == "2026-12-31"
            ),
            None,
        )
        if row_1231 is not None:
            oi = row_1231.get("foreign_futures_oi_contracts")
            self.assertTrue(oi is None or isinstance(oi, int))


if __name__ == "__main__":
    unittest.main()
