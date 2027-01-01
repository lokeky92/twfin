"""即時資產配置流向矩陣 (backend/live_asset_flows.py) 單元測試。"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import live_asset_flows as laf  # noqa: E402


class TestLiveAssetFlows(unittest.TestCase):
    def setUp(self):
        import db as _db
        self._db = _db
        self._orig_db_path = _db.DB_PATH
        self.tmp = tempfile.TemporaryDirectory()
        _db.DB_PATH = os.path.join(self.tmp.name, "asset_flows_test.db")
        _db.init_database()
        from seed_and_engine import seed_and_compute_all
        from etf_engine import build_and_compute_etf_center
        import etf_engine

        etf_engine._fetch_json = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("offline"))
        seed_and_compute_all()
        build_and_compute_etf_center()

    def tearDown(self):
        self._db.DB_PATH = self._orig_db_path
        self.tmp.cleanup()

    def test_apply_live_asset_flows_updates_all_six_rows_dynamically(self):
        conn = self._db.get_connection()
        try:
            conn.execute(
                """INSERT INTO macro_observations
                   (metric_code, period_covered, release_date, fetched_at, raw_value, cleaned_value, prev_value, mom_pct, yoy_pct, quality_grade, observation_type, revision_version, notes)
                   VALUES ('TW_EXPORT_ORDERS', '2026-11', '2026-12-20', '2026-12-23T12:00:00+08:00', 1310.5, 1310.5, 1238.2, 5.8, 62.4, 'A', 'DIRECT_STAT', 'live (官方開放資料)', 'test')"""
            )
            conn.execute(
                """INSERT OR IGNORE INTO data_dictionary
                   (metric_code, metric_name, module_id, source_id, observation_type, unit, currency,
                    seasonal_adjustment, statistical_scope, calculation_method, missing_value_policy)
                   VALUES ('INTL_USD_BROAD', '廣義美元指數', 'M03', 'SRC_FED_UST', 'DIRECT_STAT', '點(2006-01=100)', 'USD', 'NSA', 'FRED DTWEXBGS', 'FRED', 'MARK_MISSING_NO_IMPUTE')"""
            )
            conn.execute(
                """INSERT INTO macro_observations
                   (metric_code, period_covered, release_date, fetched_at, raw_value, cleaned_value, prev_value, mom_pct, yoy_pct, quality_grade, observation_type, revision_version, notes)
                   VALUES ('INTL_USD_BROAD', '2026-12-21', '2026-12-21', '2026-12-23T12:00:00+08:00', 125.37, 125.37, 124.80, 0.46, NULL, 'A', 'DIRECT_STAT', 'live (官方開放資料)', 'test')"""
            )
            conn.execute(
                """INSERT INTO macro_observations
                   (metric_code, period_covered, release_date, fetched_at, raw_value, cleaned_value, prev_value, mom_pct, yoy_pct, quality_grade, observation_type, revision_version, notes)
                   VALUES ('US_10Y_YIELD', '2026-12-21', '2026-12-21', '2026-12-23T12:00:00+08:00', 5.02, 5.02, 4.98, 0.04, NULL, 'A', 'DIRECT_STAT', 'live (官方開放資料)', 'test')"""
            )
            conn.execute(
                """INSERT OR REPLACE INTO institutional_flows
                   (period_type, period_label, release_date, market_scope, foreign_net_billion, itc_net_billion,
                    dealer_prop_billion, dealer_hedge_billion, total_3insti_billion, foreign_futures_oi_contracts,
                    margin_balance_billion, top_buy_industries, top_sell_industries, source_id, notes)
                   VALUES ('DAILY', '2026-12-23 (TWSE)', '2026-12-23', 'TWSE 上市', 104.37, -10.5, 0.0, 0.0, 93.87, -95000, 4200.0, '半導體', '傳產', 'SRC_TWSE', 'test')"""
            )
            conn.execute(
                """INSERT OR REPLACE INTO institutional_flows
                   (period_type, period_label, release_date, market_scope, foreign_net_billion, itc_net_billion,
                    dealer_prop_billion, dealer_hedge_billion, total_3insti_billion, foreign_futures_oi_contracts,
                    margin_balance_billion, top_buy_industries, top_sell_industries, source_id, notes)
                   VALUES ('MONTHLY', '2026-12', '2026-12-23', 'TWSE 上市', 280.5, 120.0, 0.0, 0.0, 400.5, NULL, NULL, '半導體', '傳產', 'SRC_TWSE', 'test')"""
            )
            conn.commit()

            res = laf.apply_live_asset_flows(conn)
            self.assertTrue(res["applied"])
            self.assertEqual(res["rows"], 6)

            rows = {r["flow_id"]: dict(r) for r in conn.execute("SELECT * FROM asset_allocation_flows")}
            self.assertEqual(set(rows.keys()), {"FLOW_01", "FLOW_02", "FLOW_03", "FLOW_04", "FLOW_05", "FLOW_06"})
            self.assertEqual(rows["FLOW_03"]["flow_direction"], "CONFIRMED_INFLOW")
            self.assertAlmostEqual(rows["FLOW_03"]["net_flow_value"], 280.5, places=1)
            self.assertIn("FRED廣義美元(DTWEXBGS) 125.37", rows["FLOW_03"]["notes"])
            self.assertNotIn("DXY", rows["FLOW_03"]["notes"])
            self.assertIn("5.02%", rows["FLOW_04"]["statistical_scope"])
            self.assertIn("1,310.5", rows["FLOW_06"]["statistical_scope"])
            self.assertEqual(rows["FLOW_06"]["period_covered"], "2026-11")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
