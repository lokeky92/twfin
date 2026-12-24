"""美股 ETF 與費城半導體指數（PHLX SOX）公開日線即時化模組單元測試（完全離線 mock）。"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import us_etf_live as uel  # noqa: E402


class TestUsEtfParsersAndTaxDrag(unittest.TestCase):
    def test_parse_yahoo_chart_json_extracts_bars_and_dividends(self):
        payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": [1734393600, 1734480000, 1734566400],
                        "indicators": {
                            "quote": [
                                {
                                    "close": [500.0, None, 505.25],
                                    "volume": [1000000, 0, 1200000],
                                }
                            ]
                        },
                        "events": {
                            "dividends": {
                                "1734393600": {"amount": 1.62, "date": 1734393600},
                            }
                        },
                    }
                ]
            }
        }
        bars, divs = uel.parse_yahoo_chart_json(payload)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0][1], 500.0)
        self.assertEqual(bars[1][1], 505.25)
        self.assertEqual(len(divs), 1)
        self.assertEqual(divs[0][1], 1.62)

    def test_parse_stooq_csv_handles_valid_and_rate_limit(self):
        csv_ok = "Date,Open,High,Low,Close,Volume\n2026-12-16,510,515,509,512.5,200000\n2026-12-17,512,516,511,514.0,250000\n"
        bars = uel.parse_stooq_csv(csv_ok)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[-1][1], 514.0)
        self.assertEqual(uel.parse_stooq_csv("Exceeded the daily hits limit"), [])

    def test_effective_drag_applies_withholding_tax_only_to_equity_and_reit(self):
        eq_drag = uel.us_effective_drag_pct("股票", 0.03, 0.02, 2.0)
        reit_drag = uel.us_effective_drag_pct("REITs不動產", 0.12, 0.05, 4.0)
        bond_drag = uel.us_effective_drag_pct("債券", 0.15, 0.05, 4.5)
        self.assertAlmostEqual(eq_drag, 0.65, places=3)
        self.assertAlmostEqual(reit_drag, 1.37, places=3)
        self.assertAlmostEqual(bond_drag, 0.20, places=3)


class TestApplyLiveUsEtf(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import db as _db
        cls._db = _db
        cls._orig_db_path = _db.DB_PATH
        cls.tmp = tempfile.TemporaryDirectory()
        _db.DB_PATH = os.path.join(cls.tmp.name, "us_etf_test.db")
        _db.init_database()
        import etf_engine
        from seed_and_engine import seed_and_compute_all

        etf_engine._fetch_json = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("offline"))
        seed_and_compute_all()
        etf_engine.build_and_compute_etf_center()

    @classmethod
    def tearDownClass(cls):
        cls._db.DB_PATH = cls._orig_db_path
        cls.tmp.cleanup()

    def _mock_fetcher(self, yahoo_sym, stooq_sym, start_date, end_date):
        n = 280
        base_d = end_date - timedelta(days=390)
        bars = []
        d = base_d
        idx = 0
        while len(bars) < n:
            if d.weekday() < 5:
                if "SOX" in yahoo_sym:
                    px = round(4800.0 + idx * 3.5, 2)
                elif "DX-Y" in yahoo_sym:
                    px = round(100.5 + idx * 0.01, 2)
                elif yahoo_sym == "SOXL":
                    px = round(28.0 + idx * 0.05, 2)
                elif yahoo_sym in ("TLT", "LQD", "SGOV"):
                    px = round(95.0 + idx * 0.01, 2)
                else:
                    px = round(420.0 + idx * 0.25, 2)
                bars.append((d.isoformat(), px, 2_000_000, round(px * 2_000_000, 2)))
                idx += 1
            d += timedelta(days=1)
        divs = []
        if "SOX" not in yahoo_sym and "DX-Y" not in yahoo_sym and yahoo_sym != "GLD":
            divs = [
                ((end_date - timedelta(days=270)).isoformat(), 1.25),
                ((end_date - timedelta(days=180)).isoformat(), 1.30),
                ((end_date - timedelta(days=90)).isoformat(), 1.35),
                ((end_date - timedelta(days=15)).isoformat(), 1.40),
            ]
        return bars, divs, "yahoo"

    def test_apply_live_us_etf_updates_all_13_etfs_and_sox(self):
        conn = self._db.get_connection()
        try:
            res = uel.apply_live_us_etf(conn, today=date(2026, 12, 18), fetch_enabled=True, fetcher=self._mock_fetcher)
            self.assertTrue(res["applied"])
            self.assertEqual(res["etfs"], 13)
            self.assertIsNotNone(res["sox"])

            us_rows = conn.execute(
                "SELECT m.etf_code, s.score_source, s.model_version, d.metrics_source FROM etf_master m "
                "JOIN etf_dual_scores s ON m.etf_code = s.etf_code "
                "JOIN etf_daily_metrics d ON m.etf_code = d.etf_code "
                "WHERE m.listing_market = 'US'"
            ).fetchall()
            self.assertEqual(len(us_rows), 13)
            for r in us_rows:
                self.assertEqual(r["score_source"], "live")
                self.assertEqual(r["model_version"], "ETF_US_LIVE_v1")
                self.assertEqual(r["metrics_source"], "live")

            sox = conn.execute(
                "SELECT cleaned_value, revision_version FROM macro_observations WHERE metric_code = 'INTL_SOX_INDEX' "
                "ORDER BY period_covered DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(sox)
            self.assertTrue(str(sox["revision_version"]).startswith("live"))

            dxy = conn.execute(
                "SELECT cleaned_value, revision_version FROM macro_observations WHERE metric_code = 'INTL_DXY' "
                "ORDER BY period_covered DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(dxy)
            self.assertTrue(str(dxy["revision_version"]).startswith("live"))

            rep_res = uel.apply_live_etf_reports(conn)
            self.assertTrue(rep_res["applied"])
            self.assertEqual(len(rep_res["reports"]), 3)
            seed_non_daily = conn.execute(
                "SELECT COUNT(*) FROM etf_research_reports WHERE report_type IN ('每週報告','每月報告','重大事件報告') AND text_source = 'seed'"
            ).fetchone()[0]
            self.assertEqual(seed_non_daily, 0)
            live_types = {
                r[0]
                for r in conn.execute(
                    "SELECT report_type FROM etf_research_reports WHERE text_source = 'live'"
                ).fetchall()
            }
            self.assertTrue({"每週報告", "每月報告", "重大事件報告"}.issubset(live_types))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
