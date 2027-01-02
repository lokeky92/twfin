"""
前端腳本測試：
1. 匯出功能的 CSV 純函式 (需要 node，沒有安裝時略過)：UTF-8 BOM、跳脫、公式注入防護
2. index.html 的 inline 事件處理器 (onclick="foo()") 所呼叫的函式，必須在 assets/js/*.js 中有定義
   (拆檔或改名後漏掉函式，會在這裡而不是使用者按下按鈕時才發現)
"""
import glob
import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(ROOT, "frontend", "assets", "js")

DRIVER = r"""
const fs = require('fs'), vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { STATE: { generated_at: '2026-11-25 22:15:39 (UTC+8)' }, console };
vm.createContext(ctx);
vm.runInContext(code + ';this.__x = { csvCell, buildCsv, exportFilename };', ctx);
const x = ctx.__x;
const out = {
  formula: x.csvCell('=1+1'), plus: x.csvCell('+cmd'), minusText: x.csvCell('-2+3'), at: x.csvCell('@SUM(A1)'),
  negNumber: x.csvCell(-5), zero: x.csvCell(0), nul: x.csvCell(null), nan: x.csvCell(NaN),
  comma: x.csvCell('a,b'), quote: x.csvCell('say "hi"'), newline: x.csvCell('a\nb'), trim: x.csvCell('  x '),
  csv: x.buildCsv([{ label: '名稱', value: r => r.n }, { label: '分數', value: r => r.s }], [{ n: '台積電', s: 88.4 }, { n: '=HYPERLINK("x")', s: null }]),
  fname: x.exportFilename('ranking', 'csv'),
};
ctx.STATE = {};
out.fnameNoDate = vm.runInContext('exportFilename("ranking", "csv")', ctx);
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過前端 CSV 測試")
class TestExportCsv(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", DRIVER, os.path.join(JS_DIR, "20-export.js")],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.out = json.loads(r.stdout)

    def test_formula_injection_neutralised(self):
        self.assertEqual(self.out["formula"], "'=1+1")
        self.assertEqual(self.out["plus"], "'+cmd")
        self.assertEqual(self.out["minusText"], "'-2+3")
        self.assertEqual(self.out["at"], "'@SUM(A1)")

    def test_numbers_stay_numeric(self):
        self.assertEqual(self.out["negNumber"], "-5")   # 數字不能被加上單引號
        self.assertEqual(self.out["zero"], "0")
        self.assertEqual(self.out["nul"], "")
        self.assertEqual(self.out["nan"], "")

    def test_quoting_and_whitespace(self):
        self.assertEqual(self.out["comma"], '"a,b"')
        self.assertEqual(self.out["quote"], '"say ""hi"""')
        self.assertEqual(self.out["newline"], "a b")
        self.assertEqual(self.out["trim"], "x")

    def test_build_csv_bom_crlf_and_rows(self):
        csv = self.out["csv"]
        self.assertTrue(csv.startswith("﻿"))
        lines = csv.lstrip("﻿").split("\r\n")
        self.assertEqual(lines[0], "名稱,分數")
        self.assertEqual(lines[1], "台積電,88.4")
        self.assertEqual(lines[2], "\"'=HYPERLINK(\"\"x\"\")\",")   # 公式被中和，且含引號所以整格加引號
        self.assertEqual(lines[3], "")                            # 結尾換行

    def test_filename_uses_data_date(self):
        self.assertEqual(self.out["fname"], "twfin_ranking_20261125.csv")
        self.assertEqual(self.out["fnameNoDate"], "twfin_ranking_export.csv")


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過前端載入流程測試")
class TestDashboardLoadFlow(unittest.TestCase):
    """冷啟動 / 離線 / 純靜態託管的資料載入行為 (以假的 fetch 在 Node 內執行 03-navigation.js)"""

    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", os.path.join(ROOT, "tests", "frontend_load_driver.js"), ROOT],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.s = json.loads(r.stdout)

    def test_file_protocol_uses_snapshot_without_any_request(self):
        s = self.s["file"]
        self.assertEqual((s["calls"], s["renders"], s["stateGen"]), (0, 1, "SNAPSHOT"))
        self.assertFalse(s["bannerShown"])

    def test_first_paint_does_not_wait_for_api(self):
        # 有內嵌快照時一定先 renderAll 一次 (第一個畫面)，API 是之後才補上的
        for name in ("sameData", "changedData", "wakesOnThird"):
            self.assertGreaterEqual(self.s[name]["renders"], 1, name)

    def test_unchanged_data_does_not_rerender_but_adopts_api_state(self):
        s = self.s["sameData"]
        self.assertEqual(s["renders"], 1)
        self.assertEqual(s["stateGen"], "API-SAME")
        self.assertEqual(s["mode"], "live")
        self.assertFalse(s["bannerShown"])

    def test_changed_data_rerenders_once(self):
        s = self.s["changedData"]
        self.assertEqual(s["renders"], 2)
        self.assertEqual(s["stateGen"], "API-CHANGED")

    def test_static_hosting_does_not_retry_and_shows_dismissible_note(self):
        for name in ("static404", "staticHtml200"):
            s = self.s[name]
            self.assertEqual(s["calls"], 1, name)        # 404 或回傳 HTML = 沒有 API，不必重試
            self.assertEqual(s["reason"], "no-api", name)
            self.assertTrue(s["bannerShown"], name)
            self.assertIn("雲端快照模式", s["banner"])
            self.assertIn("dismissApiBanner", s["banner"])
        self.assertFalse(self.s["staticDismissed"]["bannerShown"])   # 使用者關閉後不再顯示

    def test_unreachable_server_retries_three_times_then_offers_retry(self):
        s = self.s["unreachable"]
        self.assertEqual(s["calls"], 3)
        self.assertEqual(s["reason"], "unreachable")
        self.assertIn("連不上伺服器", s["banner"])
        self.assertIn("retryLoadDashboard", s["banner"])
        self.assertEqual(s["stateGen"], "SNAPSHOT")      # 仍保有快照畫面

    def test_server_waking_up_succeeds_on_third_attempt(self):
        s = self.s["wakesOnThird"]
        self.assertEqual(s["calls"], 3)
        self.assertEqual(s["mode"], "live")
        self.assertEqual(s["renders"], 2)
        self.assertFalse(s["bannerShown"])

    def test_split_deploy_loads_data_json_then_paints_before_api(self):
        # 拆分部署：index.html 沒有內嵌快照，先 fetch data.json 畫第一個畫面，再向 API 更新
        s = self.s["splitThenApi"]
        self.assertEqual(s["dataCalls"], 1)
        self.assertEqual(s["renders"], 2)               # 先用 data.json 畫一次，API 資料有變再畫一次
        self.assertEqual((s["mode"], s["stateGen"]), ("live", "API-CHANGED"))

    def test_split_deploy_on_static_hosting_has_no_api_but_still_renders(self):
        s = self.s["splitStatic"]
        self.assertEqual((s["dataCalls"], s["calls"], s["renders"]), (1, 1, 1))   # 404 不重試
        self.assertEqual(s["stateGen"], "SNAPSHOT")
        self.assertEqual(s["reason"], "no-api")
        self.assertIn("雲端快照模式", s["banner"])

    def test_html_returned_for_data_json_is_treated_as_missing(self):
        # 靜態託管常把不存在的路徑導回 index.html；不可把它當成 JSON，應退回等待 API
        s = self.s["splitDataHtml200"]
        self.assertEqual(s["renders"], 1)
        self.assertEqual((s["mode"], s["stateGen"]), ("live", "API-CHANGED"))

    def test_opening_split_page_as_file_explains_the_single_file_version(self):
        s = self.s["splitFileProtocol"]
        self.assertEqual((s["dataCalls"], s["calls"], s["renders"]), (0, 0, 0))   # file:// 不發任何請求
        self.assertTrue(s["bannerShown"])
        self.assertIn("單檔離線版", s["banner"])
        self.assertIn("--single", s["banner"])

    def test_embedded_snapshot_never_fetches_data_json(self):
        self.assertEqual(self.s["embeddedSkipsDataFile"]["dataCalls"], 0)
        self.assertEqual(self.s["embeddedSkipsDataFile"]["stateGen"], "SNAPSHOT")

    def test_without_snapshot_waits_for_api_and_reports_failure(self):
        ok = self.s["noSnapshotOk"]
        self.assertEqual((ok["renders"], ok["mode"]), (1, "live"))
        down = self.s["noSnapshotDown"]
        self.assertEqual(down["renders"], 0)
        self.assertTrue(down["bannerShown"])
        self.assertIn("無法連線到伺服器", down["banner"])
        self.assertIn("retryLoadDashboard", down["banner"])


PARITY_DRIVER = r"""
const fs = require('fs'), vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { console, document: { getElementById: () => null }, localStorage: {}, STATE: null };
vm.createContext(ctx);
vm.runInContext(code + ';this.__f = nextProposalStatus;', ctx);
const statuses = ['PENDING_APPROVAL', 'RE_RESEARCH_REQUESTED', 'APPROVED_BY_USER', 'REJECTED_BY_USER', 'IMPLEMENTED_ON_BRANCH'];
const decisions = ['APPROVE', 'REJECT', 'RE_RESEARCH', 'MARK_IMPLEMENTED', 'BOGUS'];
const out = {};
for (const s of statuses) for (const d of decisions) out[s + '|' + d] = ctx.__f(s, d);
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過前端狀態機對照測試")
class TestProposalStateMachineParity(unittest.TestCase):
    """前端 (離線模式) 的提案狀態機必須與後端 PROPOSAL_TRANSITIONS 完全一致，否則兩邊會對同一操作給出不同結果"""

    def test_frontend_matches_backend_transitions(self):
        import sys
        sys.path.insert(0, ROOT)
        from argon_multi_agent.engine.multi_agent_orchestrator import FOLDER_STATUS, PROPOSAL_TRANSITIONS

        r = subprocess.run(["node", "-e", PARITY_DRIVER, os.path.join(JS_DIR, "16-multi-agent.js")],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        js = json.loads(r.stdout)

        # 前端以 status 為鍵；pending 資料夾對應兩種 status (一般待審 / 已要求重新研究)
        statuses_of_folder = {
            "pending": ["PENDING_APPROVAL", "RE_RESEARCH_REQUESTED"], "approved": ["APPROVED_BY_USER"],
            "rejected": ["REJECTED_BY_USER"], "implemented": ["IMPLEMENTED_ON_BRANCH"],
        }
        decisions = ["APPROVE", "REJECT", "RE_RESEARCH", "MARK_IMPLEMENTED", "BOGUS"]
        for folder, statuses in statuses_of_folder.items():
            for status in statuses:
                for decision in decisions:
                    target = PROPOSAL_TRANSITIONS[folder].get(decision)
                    expected = None if target is None else (
                        "RE_RESEARCH_REQUESTED" if decision == "RE_RESEARCH" else FOLDER_STATUS[target])
                    self.assertEqual(js[f"{status}|{decision}"], expected, f"{status} + {decision}")


SENS_DRIVER = r"""
const fs = require('fs'), vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');

const WS = { available: true, delta_pct: 5.0, scenario_count: 510, industries: [
  { industry_id: 'A', base_rank: 2, min_rank: 1, max_rank: 3, top3_pct: 80.5, level_change_pct: 12.5, stability: '中等' }] };
const TS = { available: true, delta_points: 2.0, scenario_count: 508,
  by_threshold: [{ threshold_key: 'lvl4_min', label: 'LEVEL 4 總分門檻' }],
  industries: [{ industry_id: 'A', base_level: 'LEVEL 4', margin_points: 0.35, nearest_threshold: 'lvl4_min',
    level_change_pct: 41.1, stability: '不穩定' }] };
const IND_A = { industry_id: 'A', industry_name: '產業A', major_category: '科技', rotation_state: 'B', total_weighted_score: 80.5 };
const IND_U = { industry_id: 'U', industry_name: '不可評分', major_category: '其他', rotation_state: 'INSUFFICIENT_DATA', total_weighted_score: null };

async function run(state) {
  let cap = null;
  const ctx = { console, Blob, STATE: state, alert: () => {},
    document: { getElementById: () => ({ value: 'ALL' }) },
    getVisibleIndustries: () => [IND_A, IND_U] };
  vm.createContext(ctx);
  vm.runInContext(code, ctx);
  vm.runInContext('downloadBlob = function (n, b) { __cap = { n: n, b: b }; }', ctx);
  vm.runInContext('exportIndustriesCsv()', ctx);
  const c = vm.runInContext('__cap', ctx);
  return { name: c.n, text: await c.b.text(), join: vm.runInContext('joinSensitivity(STATE)', ctx) };
}

(async () => {
  const base = { generated_at: '2026-11-26 10:00:00', active_model: { version_id: 'v1' } };
  const out = {};
  out.full = await run({ ...base, weight_sensitivity: WS, threshold_sensitivity: TS });
  out.none = await run({ ...base });
  console.log(JSON.stringify(out));
})();
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過敏感度匯出測試")
class TestSensitivityInExports(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", SENS_DRIVER, os.path.join(JS_DIR, "20-export.js")],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    @staticmethod
    def _rows(text):
        import csv
        import io
        return list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))

    def test_join_merges_weight_and_threshold_by_industry(self):
        j = self.o["full"]["join"]
        self.assertEqual(set(j), {"A"})
        self.assertEqual(j["A"]["w"]["base_rank"], 2)
        self.assertEqual(j["A"]["t"]["base_level"], "LEVEL 4")

    def test_csv_has_sensitivity_columns_with_values(self):
        rows = {r["產業"]: r for r in self._rows(self.o["full"]["text"])}
        a = rows["產業A"]
        self.assertEqual(a["基準名次(全部產業)"], "2")
        self.assertEqual((a["權重擾動最佳名次"], a["權重擾動最差名次"]), ("1", "3"))
        self.assertEqual(a["權重擾動進入前三名機率(%)"], "80.5")
        self.assertEqual(a["權重敏感度穩定度"], "中等")
        self.assertEqual(a["目前預警等級"], "LEVEL 4")
        self.assertEqual(a["距最近預警門檻(分)"], "0.35")
        self.assertEqual(a["最近預警門檻"], "LEVEL 4 總分門檻")      # 顯示名稱而不是內部代號
        self.assertEqual(a["門檻擾動預警等級變動機率(%)"], "41.1")
        self.assertEqual(a["門檻敏感度穩定度"], "不穩定")
        self.assertEqual(a["敏感度設定"], "權重±5%(510種情境)；門檻±2分(508種情境)")

    def test_unrated_industry_has_empty_sensitivity_cells(self):
        u = {r["產業"]: r for r in self._rows(self.o["full"]["text"])}["不可評分"]
        for col in ("基準名次(全部產業)", "權重敏感度穩定度", "距最近預警門檻(分)", "門檻敏感度穩定度"):
            self.assertEqual(u[col], "", col)

    def test_export_still_works_without_sensitivity_payload(self):
        rows = self._rows(self.o["none"]["text"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["權重敏感度穩定度"], "")
        self.assertEqual(rows[0]["敏感度設定"], "")
        self.assertEqual(rows[0]["資料基準時間"], "2026-11-26 10:00:00")
        self.assertEqual(self.o["none"]["join"], {})

    def test_existing_columns_unchanged_and_meta_columns_stay_last(self):
        header = list(self._rows(self.o["full"]["text"])[0].keys())
        self.assertEqual(header[0], "排名")
        self.assertEqual(header[-2:], ["資料基準時間", "模型版本"])
        self.assertEqual(len(header), len(set(header)))


PULSE_DRIVER = r"""
const fs = require('fs'), vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
function el() { return { innerHTML: '', textContent: '', style: {}, parentNode: { insertBefore(n) { els[n.id] = n; } }, nextSibling: null }; }
const els = { tenSecPulseGrid: el() };
const ctx = {
  console, window: {},
  document: { getElementById: id => els[id] || null, createElement: () => el() },
  openDrawer(badge, title, sub, html) { ctx.__drawer = { badge, title, sub, html }; },
  buildSixQuestionsHtml: (a, b, c, d, e, f, meta) => [a, b, c, d, e, f, meta].join('|'),
  STATE: null,
};
vm.createContext(ctx);
vm.runInContext(code + ';this.__f = { renderTenSecPulse, openPulseDrawer };', ctx);
const mk = (n, tag) => ({ q: `Q${n}`, a: `A${n}${tag}`, sub: `S${n}`, color: '#fff', q6: ['a', 'b', 'c', 'd', 'e', 'f'], basis: `BASIS${n}` });
const out = {};
// 1. 有 home_pulse：用即時卡片，並顯示資料日期；抽屜頁尾用該卡的 basis
ctx.STATE = { generated_at: 'G', home_pulse: { flows_through: '2026-11-27', items: [1, 2, 3, 4, 5, 6].map(n => mk(n, 'LIVE')) } };
ctx.__f.renderTenSecPulse();
out.liveGrid = els.tenSecPulseGrid.innerHTML;
out.liveNote = els.pulseLiveNote.textContent;
ctx.__f.openPulseDrawer(2);
out.liveDrawer = ctx.__drawer.html;
// 2. 沒有 home_pulse (舊快照)：退回靜態卡片，並明確警告不會更新
ctx.STATE = { generated_at: 'G' };
ctx.__f.renderTenSecPulse();
out.staticGrid = els.tenSecPulseGrid.innerHTML;
out.staticNote = els.pulseLiveNote.textContent;
ctx.__f.openPulseDrawer(0);
out.staticDrawer = ctx.__drawer.html;
// 3. home_pulse 張數不對 (壞資料)：不採用，退回靜態
ctx.STATE = { generated_at: 'G', home_pulse: { items: [mk(1, 'BAD')] } };
ctx.__f.renderTenSecPulse();
out.badGrid = els.tenSecPulseGrid.innerHTML;
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過首頁摘要渲染測試")
class TestHomePulseRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", PULSE_DRIVER, os.path.join(JS_DIR, "04-overview.js")],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_live_cards_rendered_with_date_note(self):
        self.assertEqual(self.o["liveGrid"].count("pulse-pill"), 6)
        self.assertIn("A3LIVE", self.o["liveGrid"])
        self.assertIn("2026-11-27", self.o["liveNote"])
        self.assertIn("自動產生", self.o["liveNote"])

    def test_live_drawer_uses_card_basis_not_static_sources(self):
        self.assertIn("BASIS3", self.o["liveDrawer"])
        self.assertNotIn("中央銀行(2026-09/10)", self.o["liveDrawer"])

    def test_old_snapshot_falls_back_to_static_with_warning(self):
        self.assertEqual(self.o["staticGrid"].count("pulse-pill"), 6)
        self.assertNotIn("LIVE", self.o["staticGrid"])
        self.assertIn("不會隨資料更新", self.o["staticNote"])
        self.assertIn("不隨資料更新", self.o["staticDrawer"])

    def test_malformed_home_pulse_is_ignored(self):
        self.assertNotIn("BAD", self.o["badGrid"])
        self.assertEqual(self.o["badGrid"].count("pulse-pill"), 6)


LIVE_UI_DRIVER = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const dir = process.argv[1];
const stubs = {};
function el(id) {
  return stubs[id] || (stubs[id] = { id, innerHTML: '', textContent: '', style: {}, value: '5', classList: { toggle(c, on) { this['_' + c] = on; } },
    parentNode: { insertBefore(n) { stubs[n.id] = n; } }, nextSibling: null, setAttribute(k, v) { this[k] = v; } });
}
const store = {};
const ctx = {
  console, window: {}, sessionStorage: { getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } },
  document: { getElementById: el, createElement: () => ({ style: {}, setAttribute() {} }), querySelectorAll: () => [] },
  openDrawer() {}, buildSixQuestionsHtml: () => '',
};
vm.createContext(ctx);
for (const f of ['01-core.js', '02-timeline-data.js', '06-heatmap-timeline.js', '07-leaderboards-stories.js', '23-live-sankey.js']) {
  vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
}
const run = code => vm.runInContext(code, ctx);

const mk = (id, name, total, state, src, lm) => ({
  industry_id: id, industry_name: name, total_weighted_score: total, rotation_state: state, score_source: src,
  as_of_date: '2026-11-27', rev_yoy_pct: 12.3, rel_strength_20d: null, rel_strength_60d: null, representative_companies: [],
  score_capital_flow: 40, score_fundamentals: 80, score_future_growth: 60, score_institutional: 50, score_valuation: 70,
  live_agg: {}, live_metrics: lm,
});
const lm = (yoy, f, i, d, rs) => ({ yoy, cum_yoy: yoy === null ? null : yoy - 5, accel: 5, rs_pct: rs, rs_days: 5, foreign_billion: f, itc_billion: i, dealer_billion: d,
  inst_net_billion: f + i, inst_ratio_pct: 1.2, price_coverage: 1, companies: 10, turnover_billion: 100 });
const inds = [
  mk('IND_SEMI_FOUNDRY', '半導體－晶圓代工', 77.3, 'A', 'live', lm(80, 10, 5, 0, 3)),
  mk('IND_AI_SERVER', '<img src=x onerror=alert(1)>', 60.1, 'B', 'live', lm(50, -20, 1, 0, -1)),
  mk('IND_THERMAL', '散熱', 50.0, 'C', 'live', lm(30, 2, 2, 0, 0.5)),
  mk('IND_IC_DESIGN', 'IC設計', 45.0, 'C', 'live', lm(40, 0, 0, 0, null)),
  mk('IND_SHIPPING', '航運', 35.0, 'D', 'live', lm(null, -3, -1, 0, -2)),
  mk('IND_FIN_HOLDING', '金融', 28.3, 'E', 'live', lm(-50, -11, 0, 0, -6)),
];
const out = {};

// 1. 熱度圖：即時分數
ctx.__inds = inds;
run("STATE = { industries: __inds, live_top_companies: [{ data_ym: '11510' }], live_sankey: { as_of: '2026-11-27' } }");
run("renderIndustryHeatmap()");
out.liveTiles = el('industryHeatmapGrid').innerHTML;
out.liveNote = el('heatmapSourceNote').textContent;

// 2. 歷史快照：顯示「當時記下」的分數，不得配上現在的即時分數
ctx.__hist = { date: '2026-11-25', source: 'seed', scores: { IND_SEMI_FOUNDRY: { score: 41.2, state: 'D', level: 'LEVEL 1' }, IND_AI_SERVER: { score: null, state: 'C', level: null } } };
run("renderIndustryHeatmap({ IND_SEMI_FOUNDRY: 'D' }, __hist)");
out.histTiles = el('industryHeatmapGrid').innerHTML;
out.histNote = el('heatmapSourceNote').textContent;

// 2b. 時間軸：由真實快照產生，滑桿範圍隨快照數量、手寫情境移到折疊區
const pt = (date, source, avg, hot, up) => ({ date, source, scored: 14, total: 14, avg, has_prev: up !== null,
  scores: { IND_SEMI_FOUNDRY: { score: 60, state: 'A', level: 'LEVEL 3', name: '晶圓<b>代工</b>' } },
  hot: [{ name: hot, score: 70.5 }], cold: [{ name: '營建', score: 30.1 }],
  movers_up: up === null ? [] : [{ name: '散熱', delta: 4.2 }], movers_down: up === null ? [] : [{ name: '航運', delta: -3.1 }], levels: { 'LEVEL 3': 2, 'LEVEL R': 1 } });
ctx.__tl = { available: true, total_days: 3, points: [pt('2026-11-25', 'seed', 50, '舊熱門', null), pt('2026-11-26', 'seed', 51, '舊熱門2', 1), pt('2026-11-27', 'live', 52, '即時熱門', 1)] };
run("STATE = { industries: __inds, timeline_history: __tl, live_top_companies: [{ data_ym: '11510' }], home_pulse: { timeline_latest: { label: '最新（2026-11-27 盤後，即時評分）', flowSummary: 'FLOWLIVE', rotationOrder: 'ROTLIVE', keyEvent: 'EVTLIVE' } } }");
run("initTimeline()");
out.tlSlider = { min: el('timelineRangeInput').min, max: el('timelineRangeInput').max, value: el('timelineRangeInput').value };
out.tlSteps = el('timelineSteps').innerHTML;
out.tlHandwritten = el('timelineHandwritten').innerHTML;
run("onTimelineSliderInput(0)");
out.tlFirstLabel = el('timelineCurrentLabel').textContent;
out.tlFirstPanel = el('timelineSnapshotPanel').innerHTML;
out.tlFirstTiles = el('industryHeatmapGrid').innerHTML;
run("onTimelineSliderInput(1)");
out.tlMidPanel = el('timelineSnapshotPanel').innerHTML;
run("onTimelineSliderInput(2)");
out.tlLastPanel = el('timelineSnapshotPanel').innerHTML;
out.tlLastNote = el('heatmapSourceNote').textContent;
run("jumpTimelineWindow('FIRST')");
out.tlJumpFirst = el('timelineCurrentLabel').textContent;
run("STATE = { industries: __inds, timeline_history: { available: false, points: [] } }; initTimeline(); onTimelineSliderInput(0)");
out.tlNone = el('timelineCurrentLabel').textContent;

// 2c. 本週變化
ctx.__wk = { available: true, from_date: '2026-11-18', to_date: '2026-11-27', gap_days: 3, mixed_scale: true, from_source: 'seed', to_source: 'live',
  score_up: [{ name: '散熱<i>', from: 40, to: 50.5, delta: 10.5 }], score_down: [{ name: '航運', from: 60, to: 55, delta: -5 }],
  level_changes: [{ name: '金融', from: 'LEVEL 2', to: 'LEVEL 3', direction: 'up' }],
  inst: { available: true, days: 5, from: '2026-11-21', to: '2026-11-27', has_prior: true, buy: [{ name: '晶圓', value: 30.2 }], sell: [{ name: '營建', value: -8.1 }], flips: [{ name: '金融', recent: 3, prior: -4 }] } };
run("STATE = { timeline_history: { available: true, points: [], weekly: __wk } }; renderWeeklyChanges()");
out.weekly = el('weeklyChangesBox').innerHTML;
run("STATE = { timeline_history: { available: false, points: [], weekly: { available: false, reason: 'NEED2' } } }; renderWeeklyChanges()");
out.weeklyNone = el('weeklyChangesBox').innerHTML;
run("STATE = {}; renderWeeklyChanges()");
out.weeklyMissing = el('weeklyChangesBox').innerHTML;

// 3. 種子分數 (沒有 live_metrics)：維持 20 日相對強弱，且 null 不可顯示成 +null
ctx.__seed = inds.map(i => ({ ...i, score_source: 'seed', live_metrics: null }));
run("STATE = { industries: __seed }");
run("renderIndustryHeatmap()");
out.seedTiles = el('industryHeatmapGrid').innerHTML;
out.seedNote = el('heatmapSourceNote').textContent;

// 4. 排行榜
run("STATE = { industries: __inds, live_top_companies: [{ data_ym: '11510' }], live_sankey: { as_of: '2026-11-27' } }");
run("renderSixLeaderboards()");
out.boards = el('sixLeaderboardsGrid').innerHTML;
out.boardsNote = el('sixBoardsNote').textContent;
run("STATE = { industries: __seed }");
run("renderSixLeaderboards()");
out.staticBoards = el('sixLeaderboardsGrid').innerHTML;
out.staticBoardsNote = el('sixBoardsNote').textContent;

// 5. 即時桑基
ctx.__ls = {
  available: true, as_of: '2026-11-27', unit: '億元', note: '近似說明',
  institutions: [{ key: 'foreign', label: '外資', buy: 10, sell: 31, net: -21 }, { key: 'itc', label: '投信', buy: 6, sell: 0, net: 6 }, { key: 'dealer', label: '自營商', buy: 0, sell: 0, net: 0 }],
  industries: [
    { id: 'A', name: '產業甲、其他', flows: { foreign: 10, itc: 5, dealer: 0 }, net: 15, buy: 15, sell: 0, turnover: 100, coverage: 1, companies: 5 },
    { id: 'B', name: '<b>乙</b>', flows: { foreign: -31, itc: 1, dealer: 0 }, net: -30, buy: 1, sell: 31, turnover: 200, coverage: 0.9, companies: 5 },
  ],
};
run("STATE = { live_sankey: __ls }");
run("initSankeyMode()");
out.sankeyHtml = el('liveSankeyContainer').innerHTML;
out.sankeyKpi = el('liveSankeyKpis').innerHTML;
out.sankeyMode1 = { live: el('sankeyLivePane').style.display, macro: el('sankeyMacroPane').style.display, saved: store.twfin_sankey_mode };
run("setSankeyMode('macro')");
out.sankeyMode2 = { live: el('sankeyLivePane').style.display, macro: el('sankeyMacroPane').style.display, saved: store.twfin_sankey_mode };
// 沒有即時資料 → 預設顯示總體背景，且圖區有明確提示
for (const k of Object.keys(store)) delete store[k];
run("STATE = { live_sankey: { available: false, industries: [] } }");
run("initSankeyMode()");
out.noLive = { html: el('liveSankeyContainer').innerHTML, mode: run('SANKEY_MODE'), macro: el('sankeyMacroPane').style.display };
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過即時畫面渲染測試")
class TestLiveHeatmapBoardsAndSankey(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", LIVE_UI_DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    # --- 熱度圖 ---
    def test_live_tiles_show_live_score_and_relative_strength(self):
        t = self.o["liveTiles"]
        first = t.split('class="heat-tile')[1]                   # 第一個方塊 = 有即時指標的晶圓代工
        self.assertIn("77.3 分", first)
        self.assertIn("近 5 日相對大盤", first)
        self.assertNotIn("20 日相對強弱", first)
        self.assertIn("2026年10月 營收 YoY", first)
        self.assertIn("+3%", first)                              # 即時的相對強弱數字，不是舊的種子值
        self.assertIn("分數由官方即時資料重算", self.o["liveNote"])

    def test_missing_values_render_as_na_not_null(self):
        for html in (self.o["liveTiles"], self.o["seedTiles"]):
            self.assertNotIn("null", html)
            self.assertNotIn("undefined", html)
            self.assertNotIn("NaN", html)
        self.assertIn("N/A", self.o["liveTiles"])        # 航運的營收年增、IC 設計的相對強弱為空

    def test_history_snapshot_shows_recorded_scores_not_current_ones(self):
        t = self.o["histTiles"]
        self.assertIn("41.2 分", t)                              # 快照當時記下的分數
        self.assertNotIn("77.3 分", t)                           # 現在的即時分數不可出現
        self.assertIn("LEVEL 1", t)
        self.assertNotIn("營收 YoY", t)                          # 快照沒有營收與相對強弱，不可拿現在的數字充數
        self.assertIn("2026-11-25", self.o["histNote"])
        self.assertIn("種子值", self.o["histNote"])              # 舊模型快照要揭露

    def test_timeline_is_built_from_real_snapshots(self):
        self.assertEqual(self.o["tlSlider"], {"min": 0, "max": 2, "value": 2})
        self.assertIn("11-25", self.o["tlSteps"])
        self.assertIn("11-27", self.o["tlSteps"])
        self.assertIn("2026-11-25 盤後（舊模型種子分數）", self.o["tlFirstLabel"])
        self.assertIn("舊熱門", self.o["tlFirstPanel"])
        self.assertIn("沒有前一期可比較", self.o["tlFirstPanel"])
        self.assertIn("散熱（+4.2）", self.o["tlMidPanel"])     # 與前一期相比的輪動
        self.assertIn("航運（-3.1）", self.o["tlMidPanel"])
        self.assertIn("LEVEL R：1", self.o["tlMidPanel"])
        self.assertEqual(self.o["tlJumpFirst"], self.o["tlFirstLabel"])

    def test_timeline_last_point_is_live_view(self):
        self.assertIn("FLOWLIVE", self.o["tlLastPanel"])         # 疊上即時法人文字
        self.assertIn("EVTLIVE", self.o["tlLastPanel"])
        self.assertIn("分數由官方即時資料重算", self.o["tlLastNote"])   # 最新格回到即時分數畫面，不是歷史快照

    def test_handwritten_periods_are_archived_and_labelled(self):
        h = self.o["tlHandwritten"]
        self.assertIn("手寫的歷史情境回顧", h)
        self.assertIn("2024下半年", h)

    def test_timeline_without_snapshots_falls_back_with_label(self):
        self.assertIn("手寫・未更新", self.o["tlNone"])

    def test_weekly_changes_render(self):
        w = self.o["weekly"]
        self.assertIn("2026-11-18 → 2026-11-27", w)
        self.assertIn("40 → 50.5（+10.5）", w)
        self.assertIn("LEVEL 2 → LEVEL 3", w)
        self.assertIn("方向翻轉", w)
        self.assertIn("尺度與方法不同", w)                          # 舊模型 → 即時評分要警示
        self.assertIn("目前只累積 3 個快照日", w)
        self.assertNotIn("<i>", w)                                  # 名稱已跳脫
        self.assertIn("NEED2", self.o["weeklyNone"])
        self.assertIn("快照日不足", self.o["weeklyMissing"])

    def test_timeline_escapes_data(self):
        self.assertNotIn("<b>代工</b>", self.o["tlFirstTiles"])

    def test_seed_snapshot_is_labelled_as_not_updating(self):
        self.assertIn("20 日相對強弱", self.o["seedTiles"])
        self.assertIn("種子值", self.o["seedNote"])

    # --- 排行榜 ---
    def test_live_boards_have_no_hardcoded_scores_and_escape_names(self):
        b = self.o["boards"]
        self.assertEqual(b.count("lb-card"), 6)
        self.assertNotIn("88.4", b)
        self.assertNotIn("<img", b)                      # 產業名稱是動態文字，必須跳脫
        self.assertIn("&lt;img", b)
        self.assertIn("即時資料產生", self.o["boardsNote"])

    def test_live_boards_rank_by_the_right_quantity(self):
        b = self.o["boards"]
        # 第 6 榜 (即時評分最低)：金融 28.3 要出現在航運 35.0 之前
        board6 = b.split("6. ")[1]
        self.assertLess(board6.index("金融"), board6.index("航運"))
        # 第 1 榜只列「淨買超」的產業：金融 (淨賣) 不可在第 1 榜
        board1 = b.split("1. ")[1].split("2. ")[0]
        self.assertNotIn("金融", board1)
        self.assertIn("半導體", board1)

    def test_old_snapshot_falls_back_to_static_boards_with_warning(self):
        self.assertEqual(self.o["staticBoards"].count("lb-card"), 6)
        self.assertIn("不會隨資料更新", self.o["staticBoardsNote"])

    # --- 即時桑基 ---
    def test_sankey_draws_one_ribbon_per_nonzero_flow_and_escapes(self):
        h = self.o["sankeyHtml"]
        self.assertEqual(h.count('class="ls-rib"'), 4)            # 甲: 外資買、投信買；乙: 外資賣、投信買 (自營商皆 0)
        self.assertNotIn("<b>", h)
        self.assertIn("&lt;b&gt;乙&lt;/b&gt;", h)
        self.assertIn("外資 買超", h)
        self.assertIn("外資 賣超", h)
        self.assertNotIn("NaN", h)
        self.assertIn("−21", self.o["sankeyKpi"])                  # 外資淨賣用真正的負號顯示

    def test_sankey_mode_switch_and_default(self):
        self.assertEqual(self.o["sankeyMode1"], {"live": "block", "macro": "none", "saved": "live"})
        self.assertEqual(self.o["sankeyMode2"], {"live": "none", "macro": "block", "saved": "macro"})

    def test_sankey_without_live_data_shows_notice_and_macro_pane(self):
        n = self.o["noLive"]
        self.assertIn("沒有即時", n["html"])
        self.assertEqual(n["mode"], "macro")
        self.assertEqual(n["macro"], "block")


WARNINGS_DRIVER = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const dir = process.argv[1];
const stubs = {};
function el(id) {
  return stubs[id] || (stubs[id] = { id, innerHTML: '', textContent: '', style: {}, value: 'ALL',
    parentNode: { insertBefore(n) { stubs[n.id] = n; } } });
}
const ctx = { console, window: {}, document: { getElementById: el, createElement: () => ({ style: {} }) } };
vm.createContext(ctx);
for (const f of ['01-core.js', '08-pro-tables.js']) vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
const w = (id, lvl, src, text) => ({ warning_id: id, industry_name: '<b>產業</b>', alert_level: lvl, signal_category: '基本面居前', horizon: '中期',
  credibility_grade: 'A級', triggered_at: '2026-11-27', trigger_reason: text, raw_data_evidence: text, publisher: 'MOPS',
  counter_evidence: text, invalidation_conditions: text, missing_data_notes: text, text_source: src });
const out = {};
ctx.__live = [w('LIVE_A', 'LEVEL 3', 'live', '<img src=x onerror=alert(1)>'), w('LIVE_B', 'LEVEL R', 'live', '一般文字')];
vm.runInContext("STATE = { warnings: __live }; renderWarnings()", ctx);
out.live = el('warningsContainer').innerHTML; out.liveNote = el('warningsSourceNote').textContent;
ctx.__seed = [w('WARN_1', 'LEVEL 1', 'seed', '手寫')];
vm.runInContext("STATE = { warnings: __seed }; renderWarnings()", ctx);
out.seed = el('warningsContainer').innerHTML; out.seedNote = el('warningsSourceNote').textContent;
el('warningLevelFilter').value = 'LEVEL R';
vm.runInContext("STATE = { warnings: __live }; renderWarnings()", ctx);
out.filtered = el('warningsContainer').innerHTML;
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過預警渲染測試")
class TestWarningsRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", WARNINGS_DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_every_dynamic_field_is_escaped(self):
        h = self.o["live"]
        self.assertNotIn("<img", h)
        self.assertNotIn("<b>產業", h)
        self.assertIn("&lt;img", h)
        self.assertIn("&lt;b&gt;產業&lt;/b&gt;", h)

    def test_source_banner_distinguishes_live_from_handwritten(self):
        self.assertIn("2 則預警", self.o["liveNote"])
        self.assertIn("自動產生", self.o["liveNote"])
        self.assertIn("手寫", self.o["seedNote"])
        self.assertIn("不會隨資料更新", self.o["seedNote"])

    def test_level_filter_still_works(self):
        self.assertEqual(self.o["live"].count('class="card"'), 2)
        self.assertEqual(self.o["filtered"].count('class="card"'), 1)
        self.assertIn("LEVEL R", self.o["filtered"])


PRO_TABLES_DRIVER = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const dir = process.argv[1];
const stubs = {};
function el(id) {
  return stubs[id] || (stubs[id] = { id, innerHTML: '', textContent: '', style: {}, value: 'ALL', tagName: 'DIV',
    parentNode: { insertBefore(n) { stubs[n.id] = n; } } });
}
const ctx = { console, window: {}, document: { getElementById: el, createElement: () => ({ style: {} }) }, renderLiveTopCompanies() {} };
vm.createContext(ctx);
for (const f of ['01-core.js', '08-pro-tables.js']) vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
const run = c => vm.runInContext(c, ctx);
const out = {};

// 三大法人
const row = (src, type, label, extra) => Object.assign({ period_type: type, period_label: label, release_date: '2026-11-27', foreign_net_billion: -296.28,
  itc_net_billion: 85.19, dealer_prop_billion: 1, dealer_hedge_billion: 2, total_3insti_billion: -213.04, foreign_futures_oi_contracts: null,
  margin_balance_billion: null, top_buy_industries: '<b>買</b>', top_sell_industries: '賣', notes: '備註', text_source: src }, extra || {});
ctx.__insti = [row('live', 'DAILY', '2026-11-27 官方'), row('computed', 'WEEKLY', '2026-W48'), row('seed', 'DAILY', '2026-11-19 手寫', { foreign_net_billion: null })];
run("STATE = { institutional_flows: __insti }; renderInstiFlows()");
out.insti = el('instiFlowsBody').innerHTML; out.instiNote = el('instiSourceNote').textContent;
ctx.__insti2 = [row('seed', 'DAILY', '手寫')];
run("STATE = { institutional_flows: __insti2 }; renderInstiFlows()");
out.instiSeedNote = el('instiSourceNote').textContent;

// 個股名單
const comp = (src, name) => ({ ticker: '1111', company_name: name, industry_name: '產業', supply_chain_position: '電子', watchlist_category: '優先研究',
  latest_rev_period: '2026-10', latest_rev_billion_twd: null, rev_mom_pct: null, rev_yoy_pct: 80.5, pe_ratio_status: 'P/E 10', institutional_ownership_trend: '買',
  bull_case: name, bear_case: '無', valuation_risk: '無', invalidation_condition: '無', as_of_date: '2026-11-27', publisher: 'MOPS', text_source: src });
ctx.__c = [comp('live', '<img src=x onerror=alert(1)>')];
run("STATE = { companies: __c }; renderCompanies()");
out.comp = el('companiesContainer').innerHTML; out.compNote = el('companiesSourceNote').textContent;
ctx.__c2 = [comp('seed', '手寫')];
run("STATE = { companies: __c2 }; renderCompanies()");
out.compSeedNote = el('companiesSourceNote').textContent;

// 報告
const rep = (src, title) => ({ report_title: title, frequency: '每日', version_tag: 'v1', update_status: '即時產生', as_of_cutoff_date: '2026-11-27', primary_sources: '官方',
  executive_summary: '<script>x</script>', key_findings: [{ section: '一', content: '<b>內容</b>' }], counter_evidence: '反', assumptions_and_limits: '限', tracking_indicators: '追', text_source: src });
ctx.__r = [rep('live', '日報'), rep('seed', '季報')];
run("STATE = { research_reports: __r }; renderReports()");
out.rep = el('reportsContainer').innerHTML; out.repNote = el('reportsSourceNote').textContent;
ctx.__r2 = [rep('seed', '手寫')];
run("STATE = { research_reports: __r2 }; renderReports()");
out.repSeedNote = el('reportsSourceNote').textContent;
// 情境條件監控
ctx.__sm = { flows_through: '2026-11-27', note: 'n', conditions: [
  { id: 'a', scenario: 'BULL', role: 'trigger', label: '美債 <b>殖利率</b> 回落', rule: '< 4.5', value: 4.4, as_of: '2026-11-26', source: 'live', unit: '%', met: true, origin: '樂觀情境 成立條件 1' },
  { id: 'b', scenario: 'BULL', role: 'trigger', label: '費半', rule: '≥ 8400', value: null, as_of: null, source: null, unit: null, met: null, origin: 'x' },
  { id: 'c', scenario: 'BASE', role: 'invalidation', label: '跌破 35,500', rule: '< 35500', value: 35000, as_of: '2026-11-27', source: 'live', unit: '點', met: true, origin: 'y' },
  { id: 'd', scenario: 'BEAR', role: 'trigger', label: '匯率', rule: '> 33.2', value: 32.9, as_of: '2026-11-20', source: 'seed', unit: '', met: false, origin: 'z' } ],
  summary: { BULL: { triggers_total: 5, live_met: 1, live_known: 1, seed_met: 0, seed_known: 0, no_data: 1, invalidation_hit: [] },
             BASE: { triggers_total: 5, live_met: 0, live_known: 0, seed_met: 0, seed_known: 0, no_data: 0, invalidation_hit: ['c'] },
             BEAR: { triggers_total: 5, live_met: 0, live_known: 0, seed_met: 0, seed_known: 1, no_data: 0, invalidation_hit: [] } } };
run("STATE = { scenario_monitor: __sm }; renderScenarioMonitor()");
out.scenMon = el('scenarioMonitorContainer').innerHTML;
run("STATE = {}; renderScenarioMonitor()");
out.scenMonNone = el('scenarioMonitorContainer').innerHTML;
ctx.__r3 = [rep('live', '日報'), Object.assign(rep('live', '季報'), { frequency: '每季' })];
run("STATE = { research_reports: __r3 }; renderReports()");
out.repLiveQNote = el('reportsSourceNote').textContent;

// 總體指標：年增為 null 不可顯示 null
ctx.__m = [{ metric_code: 'TW_TAIEX_INDEX', module_id: 'M01', observation_type: 'DIRECT_STAT', metric_name: '加權指數', quality_grade: 'A', cleaned_value: 39308.08, unit: '點',
  prev_value: 39151.81, mom_pct: 0.4, yoy_pct: null, notes: '即時', period_covered: '2026-11-27', release_date: '2026-11-27', source_url: 'u', publisher: 'p', revision_version: 'v' }];
run("STATE = { macro_latest: __m }; renderMacroCards()");
out.macro = el('macroCardsContainer').innerHTML; out.macroNote = el('macroSourceNote').textContent;
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過專業表格渲染測試")
class TestProTablesRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", PRO_TABLES_DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_institutional_rows_show_their_source_and_escape(self):
        h = self.o["insti"]
        self.assertIn("官方逐日", h)
        self.assertIn("由逐日加總", h)
        self.assertIn("手寫歷史", h)
        self.assertNotIn("<b>買", h)
        self.assertIn("&lt;b&gt;買&lt;/b&gt;", h)
        self.assertIn("N/A", h)                                   # 手寫歷史列的外資為空 → 不可顯示 null
        self.assertNotIn("null", h)
        self.assertIn("官方逐日", self.o["instiNote"])
        self.assertIn("手寫歷史", self.o["instiNote"])
        self.assertIn("已不顯示", self.o["instiNote"])               # 與官方重疊的手寫列要說明被拿掉了
        self.assertIn("不會隨資料更新", self.o["instiSeedNote"])

    def test_companies_escape_and_tolerate_missing_numbers(self):
        h = self.o["comp"]
        self.assertNotIn("<img", h)
        self.assertIn("&lt;img", h)
        self.assertNotIn("null", h)
        self.assertIn("N/A", h)
        self.assertIn("機械式篩選", self.o["compNote"])
        self.assertIn("人工挑選", self.o["compSeedNote"])

    def test_scenario_monitor_renders_conditions_without_probabilities(self):
        h = self.o["scenMon"]
        self.assertIn("✅ 成立", h)
        self.assertIn("— 無資料", h)
        self.assertIn("❌ 未成立", h)
        self.assertIn("即時資料 1/1 條成立", h)
        self.assertIn("手寫數值 0/1", h)
        self.assertIn("已觸發失效條件：1 項", h)
        self.assertIn("不再顯示主觀機率", h)
        self.assertNotIn("<b>殖利率</b>", h)                         # 條件文字已跳脫
        self.assertIn("沒有情境條件監控資料", self.o["scenMonNone"])

    def test_reports_escape_and_label_each_source(self):
        h = self.o["rep"]
        self.assertNotIn("<script>", h)
        self.assertNotIn("<b>內容", h)
        self.assertIn("&lt;script&gt;", h)
        self.assertIn("badge-grade-A", h)                        # 即時報告
        self.assertIn("badge-grade-C", h)                        # 手寫報告
        self.assertIn("每季報告目前仍是手寫", self.o["repNote"])
        self.assertIn("每日／每週／每月／每季報告都由官方即時資料", self.o["repLiveQNote"])     # 季報也即時產生後，說明改變
        self.assertIn("沒有總體經濟與財報資料", self.o["repLiveQNote"])
        self.assertIn("不會隨資料更新", self.o["repSeedNote"])

    def test_macro_card_handles_missing_yoy(self):
        m = self.o["macro"]
        self.assertIn("年增：N/A", m)
        self.assertNotIn("null", m)
        self.assertIn("加權指數為證交所每日收盤", self.o["macroNote"])


ETF_UI_DRIVER = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const dir = process.argv[1];
const ctx = { console, window: {}, document: { getElementById: () => null, createElement: () => ({ style: {} }) } };
vm.createContext(ctx);
for (const f of ['01-core.js', '09-etf-center.js']) vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
const run = c => vm.runInContext(c, ctx);
const out = {};
out.nums = run("[fmtEtfNum(null), fmtEtfNum(undefined), fmtEtfNum(NaN), fmtEtfNum(1.234, true, 1), fmtEtfNum(-1.234, true, 1), fmtEtfNum(0, true), fmtEtfPct(null), fmtEtfPct(2.5, true, 1), fmtEtfPct(-3, false)]");
out.badgeLive = run("etfLiveBadge({ score_source: 'live' })");
out.badgeSeed = run("etfLiveBadge({ score_source: 'seed' })");
out.noLive = run("etfLiveMetricsHtml({ live: null })");
ctx.__e = { live: { last_date: '2026-11-27', history_days: 250, ret_1m: 1.234, ret_3m: null, ret_6m: -2.5, ret_1y: 20, vol_ann: 18.2, mdd: -12.3, dd_from_high: -4.5,
  beta: 1.02, corr_taiex: 0.99, corr_0050: null, insti_billion: -3.456, insti_ratio_pct: -0.21, turnover_20d_billion: 12.3 } };
out.live = run("etfLiveMetricsHtml(__e)");
ctx.__e2 = { live: Object.assign({}, ctx.__e.live, { div_ttm: 3.6, div_count: 12, dividend_yield_pct: 4.52, ret_1y_total: 24.3, div_note: null }) };
out.liveDiv = run("etfLiveMetricsHtml(__e2)");
ctx.__e3 = { live: Object.assign({}, ctx.__e.live, { div_ttm: null, dividend_yield_pct: null, ret_1y_total: null, div_note: '上市未滿一年，配息率與含息報酬留空' }) };
out.liveNoDiv = run("etfLiveMetricsHtml(__e3)");
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過 ETF 畫面測試")
class TestEtfUiHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", ETF_UI_DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_missing_numbers_render_as_na_never_null(self):
        self.assertEqual(self.o["nums"], ["N/A", "N/A", "N/A", "+1.2", "-1.2", "+0", "N/A", "+2.5%", "-3%"])

    def test_source_badges(self):
        self.assertIn("即時評分", self.o["badgeLive"])
        self.assertIn("手寫評分", self.o["badgeSeed"])

    def test_dividend_line_shows_values_or_reason(self):
        h = self.o["liveDiv"]
        self.assertIn("配息率 4.52%", h)
        self.assertIn("12 次", h)
        self.assertIn("+24.3%", h)
        self.assertIn("非預期殖利率", h)                              # 說明這是過去配息
        self.assertNotIn("null", h)
        n = self.o["liveNoDiv"]
        self.assertIn("上市未滿一年", n)
        self.assertNotIn("含息報酬 1 年", n)                          # 沒資料就不顯示數字
        self.assertNotIn("配息與含息報酬", self.o["live"])             # 沒有任何配息欄位時不多出一行

    def test_live_metrics_block(self):
        self.assertEqual(self.o["noLive"], "")                       # 美股 ETF 沒有即時指標區塊
        h = self.o["live"]
        self.assertIn("官方逐日行情，2026-11-27", h)
        self.assertIn("1 月 +1.2%", h)
        self.assertIn("3 月 N/A", h)                                  # 資料不足不可印成 null
        self.assertIn("與 0050 相關 N/A", h)
        self.assertIn("-3.46 億元", h)
        self.assertIn("不含息", h)
        self.assertIn("沒有官方即時來源", h)
        self.assertNotIn("null", h)
        self.assertNotIn("NaN", h)


MA_UI_DRIVER = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const dir = process.argv[1];
const stubs = {};
function el(id) {
  return stubs[id] || (stubs[id] = { id, innerHTML: '', textContent: '', style: {}, value: '', classList: { add() {}, remove() {}, toggle() {} },
    parentNode: { insertBefore() {} }, querySelectorAll: () => [] });
}
const store = {};
const ctx = { console, window: { addEventListener() {} }, localStorage: { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = v; } },
  document: { getElementById: el, createElement: () => ({ style: {} }), querySelectorAll: () => [], addEventListener() {} },
  alert() {}, apiPost: async () => { throw new Error('no api'); } };
vm.createContext(ctx);
for (const f of ['01-core.js', '16-multi-agent.js']) vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
const run = c => vm.runInContext(c, ctx);
const rpt = id => ({ agent_name: id, data_timestamp_used: 't', current_system_problems: '<script>x</script>', research_evidence: 'e', identified_defects: 'd',
  improvement_suggestions: 's', expected_effects: 'x', potential_risks: 'r' });
const mk = origin => ({ session_id: 'SESSION-LIVE-1', origin, started_at: '2026-11-27T22:00:00+08:00', topic: 't',
  phase2_independent_reports: Object.fromEntries(['AGENT_01', 'AGENT_02', 'AGENT_03', 'AGENT_04', 'AGENT_05', 'AGENT_06'].map(a => [a, rpt(a)])),
  phase3_cross_reviews: [{ reviewer_id: 'AGENT_01', target_agent_id: 'AGENT_02', review_stance: '<b>支持</b>', comment: '<img src=x onerror=alert(1)>' }],
  phase4_rebuttals: [], phase5_synthesis: {}, phase6_proposals: [] });
const out = {};
ctx.__live = mk('live_audit');
run("STATE = { multi_agent_center: __live }");
const before = JSON.stringify(ctx.__live.phase2_independent_reports.AGENT_01);
out.guard = run("runCloudClientMultiAgentSession('主題')");                          // 真實稽核存在時，瀏覽器不可再用假資料覆蓋
out.unchanged = JSON.stringify(run("STATE.multi_agent_center").phase2_independent_reports.AGENT_01) === before;
ctx.__hand = mk('handwritten');
run("STATE = { multi_agent_center: __hand, generated_at: 'G', etf_center: { etfs: [] }, industries: [], live_summary: {} }");
out.handSim = run("runCloudClientMultiAgentSession('主題')");                         // 手寫記錄時維持原行為
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過多代理畫面測試")
class TestMultiAgentUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", MA_UI_DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_browser_simulation_never_overwrites_a_real_audit(self):
        self.assertFalse(self.o["guard"])
        self.assertTrue(self.o["unchanged"])

    def test_handwritten_record_keeps_previous_behaviour(self):
        self.assertTrue(self.o["handSim"])


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過快照組成說明測試")
class TestSnapshotCompositionNote(unittest.TestCase):
    DRIVER = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const ctx = { console, window: {}, document: { getElementById: () => null, createElement: () => ({ style: {} }) } };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], '01-core.js'), 'utf8'), ctx);
const run = c => vm.runInContext(c, ctx);
console.log(JSON.stringify({
  mixed: run("snapshotCompositionHtml({ seed: ['2026-11-25', '2026-11-26'], live: ['2026-11-27'] })"),
  empty: run("snapshotCompositionHtml(null)"),
  liveOnly: run("snapshotCompositionHtml({ seed: [], live: ['2026-11-27'] })"),
  escaped: run("snapshotCompositionHtml({ seed: ['<b>x</b>'], live: [] })"),
}));
"""

    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", cls.DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_mixed_composition_names_each_group_and_discloses_the_difference(self):
        h = self.o["mixed"]
        self.assertIn("舊模型 2 天（11-25、11-26", h)
        self.assertIn("即時評分 1 天（11-27", h)
        self.assertIn("內建種子值", h)
        self.assertIn("尺度與方法不同", h)

    def test_missing_data_renders_nothing_and_values_are_escaped(self):
        self.assertEqual(self.o["empty"], "")
        self.assertIn("舊模型 0 天（無", self.o["liveOnly"])
        self.assertNotIn("<b>", self.o["escaped"])


ETF_CHARTS_DRIVER = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const dir = process.argv[1];
const stubs = {};
function el(id) {
  return stubs[id] || (stubs[id] = { id, innerHTML: '', textContent: '', style: {}, value: 'ALL', tagName: 'DIV', options: [], children: [], dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, appendChild() {}, addEventListener() {}, setAttribute() {}, getAttribute: () => null,
    querySelectorAll: () => [], parentNode: { insertBefore(n) { stubs[n.id] = n; } } });
}
const ctx = { console, window: {}, localStorage: { getItem: () => null, setItem() {} }, alert() {},
  document: { getElementById: el, createElement: () => ({ style: {}, classList: { add() {} } }), querySelectorAll: () => [], addEventListener() {} } };
vm.createContext(ctx);
for (const f of ['01-core.js', '09-etf-center.js', '10-etf-proposal-helpers.js', '11-etf-lists.js', '12-etf-charts.js', '13-etf-compare.js', '14-etf-portfolio.js', '15-etf-reports.js'])
  vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
const run = c => vm.runInContext(c, ctx);

const mk = (code, market, src, extra) => Object.assign({ etf_code: code, etf_name: code + '名<i>', listing_market: market, score_source: src, is_leveraged_or_inverse: 0,
  total_score_a_long_term: 60, total_score_b_short_mid: 40, conclusion_a_long_term: '條件普通', conclusion_b_short_mid: '風險偏高',
  primary_net_flow_value: null, return_1y_total_pct: null, twd_adjusted_1y_return_pct: null, annualized_volatility_pct: null, live: null }, extra || {});
const curve = (start, n, step) => Array.from({ length: n }, (_, i) => [`2026-0${1 + Math.floor(i / 10)}-${String(1 + (i % 10) * 2).padStart(2, '0')}`, start + i * step]);
ctx.__etfs = [
  mk('0050', 'TW', 'live', { live: { curve: curve(100, 30, 1), history_days: 260 }, total_score_a_long_term: 63.1, total_score_b_short_mid: 43.7 }),
  mk('0056', 'TW', 'live', { live: { curve: curve(50, 30, -0.5), history_days: 260 }, total_score_a_long_term: 69.2, total_score_b_short_mid: 37.8 }),
  mk('00631L', 'TW', 'live', { is_leveraged_or_inverse: 1, live: { curve: curve(10, 30, 0.1), history_days: 260 } }),
  mk('VOO', 'US', 'seed', { total_score_a_long_term: 91.9, total_score_b_short_mid: 68.8, conclusion_b_short_mid: '持續觀察', primary_net_flow_value: 68.5,
    return_1y_total_pct: 28.4, annualized_volatility_pct: 14.6 }),
  mk('SMH', 'US', 'seed', { total_score_a_long_term: 74.6, total_score_b_short_mid: 57, conclusion_b_short_mid: '等待更佳條件', primary_net_flow_value: -14.5,
    return_1y_total_pct: 44.5, annualized_volatility_pct: 32.4 }),
];
const out = {};
run("STATE = { etf_center: { etfs: __etfs } }");

// 圖 4：只畫真實走勢
run("ETF_PERF_HORIZON = '1Y'; renderChart4PerfCurve()");
out.c4 = el('etfChart4PerfCurveBox').innerHTML;
run("ETF_PERF_HORIZON = '3Y'; renderChart4PerfCurve()");
out.c43y = el('etfChart4PerfCurveBox').innerHTML;
run("ETF_PERF_HORIZON = '1Y'");

// 圖 7：沒有數字的不可畫成 0
run("renderChart7RiskReturn()");
out.c7 = el('etfChart7ScatterBox').innerHTML; out.c7note = el('etfChart7Note').textContent;

// 圖 1：沒有申贖數字的不可畫成 0
run("renderChart1Flows()");
out.c1 = el('etfChart1FlowsBox').innerHTML; out.c1note = el('etfChart1Note').textContent;

// 圖 2 / 3：依分數來源分開排名
run("renderChart2And3Scores()");
out.c2 = el('etfChart2LongScoreBox').innerHTML; out.c3 = el('etfChart3ShortScoreBox').innerHTML;

// 決策摘要：依來源分開 (其餘區塊的渲染函式換成空函式，只驗證這裡要測的部分；圖表函式上面已單獨執行過)
for (const fn of ['renderEtfLists', 'renderChart1Flows', 'renderChart2And3Scores', 'renderChart4PerfCurve', 'renderChart5HoldingsDist',
                  'renderEtfComparator', 'renderChart7RiskReturn', 'renderUserPortfolioAnalysis', 'renderEtfReportsAndBacktests', 'renderArgonMultiAgentCenter']) {
  run(`${fn} = function () {}`);
}
run("renderEtfDecisionCenter()");
out.sec2 = el('etfSec2DecisionSummary').innerHTML; out.sec2note = el('etfSec2Note').textContent;
out.sec1note = el('etfSec1Note').textContent; out.sec4note = el('etfSec4Note').textContent;
out.sec1empty = el('etfSec1GlobalEnv').innerHTML;
// 第一區：有資料時全部從 STATE 讀，即時／手寫分開標示
run(`STATE = { etf_center: { etfs: __etfs.filter(e => e.etf_code !== 'SMH').concat([{ etf_code: 'SMH', listing_market: 'US', close_price: 431.04, trade_date: '2026-11-20', metrics_source: 'seed', score_source: 'seed' }]) },
  macro_latest: [
    { metric_code: 'TW_NDC_SCORE', cleaned_value: 40, period_covered: '2026-10', revision_version: 'live (官方開放資料)' },
    { metric_code: 'US_10Y_YIELD', cleaned_value: 4.85, period_covered: '2026-11-25', revision_version: 'live (官方開放資料)' },
    { metric_code: 'INTL_VIX', cleaned_value: 26.8, period_covered: '2026-11-26', revision_version: 'live (官方開放資料)' },
    { metric_code: 'INTL_USD_BROAD', cleaned_value: 125.37, period_covered: '2026-11-25', revision_version: 'live (官方開放資料)' },
    { metric_code: 'TW_MOPS_TOTAL_REV', cleaned_value: 6.8635, yoy_pct: 45.49, period_covered: '2026-10', revision_version: 'live (官方開放資料)' } ],
  institutional_flows: [
    { period_type: 'DAILY', text_source: 'live', release_date: '2026-11-26', foreign_net_billion: -100, total_3insti_billion: -80 },
    { period_type: 'DAILY', text_source: 'live', release_date: '2026-11-27', foreign_net_billion: -296.28, total_3insti_billion: -213.03 },
    { period_type: 'DAILY', text_source: 'live', release_date: '2026-10-30', foreign_net_billion: 999, total_3insti_billion: 999 },
    { period_type: 'QUARTERLY', text_source: 'seed', release_date: '2026-11-30', foreign_net_billion: 5000, total_3insti_billion: 5000 } ] }`);
run("renderEtfDecisionCenter()");
out.sec1 = el('etfSec1GlobalEnv').innerHTML; out.sec1note2 = el('etfSec1Note').textContent;
// 第四區：白話解讀由規則產生
const hold = (code, name, w) => ({ constituent_code: code, constituent_name: name, weight_pct: w, as_of_date: '2026-11-20' });
const rich = (code, sub, cls, extra, live) => mk(code, 'TW', 'live', Object.assign({ asset_class: cls, sub_category: sub, name_tag: 1, holdings: [], max_single_weight_pct: 5, max_single_holding_name: '2382 廣達 (4.2%)',
  live: Object.assign({ history_days: 260, curve: [], facts: { b1: '加權指數相對 60 日均線 -12.9%、近 20 日波動度 61.9%' } }, live || {}) }, extra));
ctx.__rich = [
  rich('0050', '台灣大型權值型 ETF', '股票', { total_score_a_long_term: 63, total_score_b_short_mid: 43, max_single_weight_pct: 56.8, max_single_holding_name: '2330 台積電 (56.8%)',
    holdings: [hold('2330', '台積電', 56.8), hold('2317', '鴻海', 5.4)] }, { dividend_yield_pct: 1.73, ret_1y: 40.1, ret_1y_total: 49.1 }),
  rich('0052', '科技產業 ETF', '股票', { max_single_weight_pct: 63.2, max_single_holding_name: '2330 台積電 (63.2%)', holdings: [hold('2330', '台積電', 63.2), hold('2454', '聯發科', 5.8)] }, { dividend_yield_pct: null, ret_1y: 50, ret_1y_total: null }),
  rich('0056', '高股息 ETF', '股票', { total_score_a_long_term: 69.2, total_score_b_short_mid: 37.8 }, { dividend_yield_pct: 10.51, ret_1y: -3.2, ret_1y_total: 7.3 }),
  rich('00937B', '債券 ETF (長天期投資等級公司債)', '債券', { bond_duration_years: 15.4 }, { dividend_yield_pct: 6.06, ret_1y: -5.63, vol_ann: 8.73, mdd: -11.5 }),
  rich('00631L', '槓桿', '股票', { is_leveraged_or_inverse: 1, max_single_weight_pct: 100, holdings: [hold('2330', '台積電', 100)] }, {}),
  mk('VOO', 'US', 'seed', { asset_class: '股票', sub_category: '高股息 ETF' }),
];
run("STATE = { etf_center: { etfs: __rich }, macro_latest: [{ metric_code: 'US_10Y_YIELD', cleaned_value: 4.85, period_covered: '2026-11-25', revision_version: 'live (官方開放資料)' }] }");
out.plain = run("renderEtfPlainReading(__rich)");
run("STATE = { etf_center: { etfs: [] } }");
out.plainEmpty = run("renderEtfPlainReading([])");
out.aumManual = run("etfAumTag(__rich[0])");
out.aumOfficial = run("etfAumTag({ live: { aum_source: 'official', aum_as_of: '2026-11-27' } })");
out.aumChangeNull = run("etfAumChangeText({ aum_change_1m_pct: null })");
out.aumChangeNum = run("etfAumChangeText({ aum_change_1m_pct: 11.1 })");
out.aumChangeNeg = run("etfAumChangeText({ aum_change_1m_pct: -2.5 })");
out.spark = run("etfSparkline([['2026-01-02', 100], ['2026-01-03', 110], ['2026-01-04', 105]])");
out.sparkEmpty = run("etfSparkline([['2026-01-02', 100]])");
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過 ETF 圖表執行測試")
class TestEtfChartsExecute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", ETF_CHARTS_DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_performance_chart_draws_only_real_curves(self):
        c4 = self.o["c4"]
        self.assertEqual(c4.count("<polyline"), 2)                       # 0050、0056 有真實走勢；槓桿型不在比較清單；美股沒有官方歷史，不畫
        self.assertNotIn("00631L", c4)
        self.assertNotIn("VOO", c4)
        self.assertNotIn("SMH", c4)
        self.assertIn("自 01-01", c4)                                    # 標明走勢起點
        self.assertIn("沒有 3 年或 5 年的實際走勢", self.o["c43y"])        # 3Y/5Y 不外推
        self.assertNotIn("<polyline", self.o["c43y"])

    def test_scatter_and_flow_charts_skip_missing_numbers(self):
        for key in ("c7", "c1"):
            self.assertNotIn("NaN", self.o[key])
            self.assertNotIn("null", self.o[key])
        self.assertIn("VOO", self.o["c7"])
        self.assertNotIn("0050", self.o["c7"])                           # 台股沒有含息報酬 → 未畫入，而不是畫在 0%
        self.assertIn("未畫入", self.o["c7note"])
        self.assertIn("VOO", self.o["c1"])
        self.assertNotIn("0050", self.o["c1"])
        self.assertIn("未畫入", self.o["c1note"])

    def test_rankings_are_split_by_score_source_and_escape_names(self):
        for key in ("c2", "c3"):
            h = self.o[key]
            self.assertIn("台股（即時評分）", h)
            self.assertIn("美股（手寫評分", h)
            self.assertLess(h.index("台股（即時評分）"), h.index("美股（手寫評分"))
            self.assertNotIn("<i>", h)
            self.assertIn("&lt;i&gt;", h)
        a = self.o["c2"]
        tw, us = a.split("美股（手寫評分")[0], a.split("美股（手寫評分")[1]
        self.assertIn("0056", tw)
        self.assertNotIn("VOO", tw)                                      # 美股不會混進台股的排名
        self.assertIn("VOO", us)
        self.assertNotIn("00631L", a)                                    # 長期配置排名不含槓桿型

    def test_decision_summary_never_compares_the_two_score_scales(self):
        h = self.o["sec2"]
        self.assertIn("台股（即時公式評分）", h)
        self.assertIn("美股（手寫評分，不會更新）", h)
        self.assertNotIn("11/20 費半", h)                                # 手寫的事件敘述已移除
        self.assertNotIn("<i>", h)
        self.assertIn("分開呈現", self.o["sec2note"])
        self.assertIn("手寫", self.o["sec1note"])
        self.assertIn("手寫", self.o["sec4note"])

    def test_global_env_is_driven_by_live_data_not_handwritten_text(self):
        h = self.o["sec1"]
        self.assertIn("景氣 40 分 紅燈", h)
        self.assertIn("4.85%", h)
        self.assertIn("26.8", h)
        self.assertIn("+45.5%", h)
        self.assertNotIn("4.97", h)                                      # 舊手寫的美債 4.97% 已不存在
        self.assertNotIn("41 分", h)
        self.assertNotIn("0050 吸金", h)
        self.assertIn("-396", h)                                         # 外資本月累計 = -100 + -296.28，不含 10 月與非逐日列
        self.assertNotIn("+5,000", h)
        # SMH 是手寫／待更新數值 → 標手寫；廣義美元與 VIX 為即時
        smh = h[h.index("美股半導體 ETF (SMH)"):]
        self.assertIn("手寫", smh[:smh.index("</tr>")])
        usd = h[h.index("廣義美元指數 (FRED DTWEXBGS)"):]
        self.assertIn("即時", usd[:usd.index("</tr>")])
        vix = h[h.index("VIX 恐慌指數"):]
        self.assertIn("即時", vix[:vix.index("</tr>")])
        self.assertIn("即時", self.o["sec1note2"])
        self.assertIn("手寫", self.o["sec1note2"])

    def test_plain_reading_is_rule_generated_from_live_fields(self):
        h = self.o["plain"]
        for stale in ("27.4", "-10.67", "58.2%", "63.5%", "5.12%", "62.6%", "SGOV", "SCHD", "LQD"):
            self.assertNotIn(stale, h)                                  # 舊手寫文章裡的數字／美股標的都不在了
        self.assertIn("10.51%", h)                                      # 0056 即時配息率
        self.assertIn("+7.3%", h)                                       # 含息報酬
        self.assertIn("—", h)                                           # 0052 沒有配息率 → 顯示「—」，不當 0
        self.assertNotIn("NaN", h)
        self.assertNotIn("undefined", h)
        self.assertNotIn("VOO", h)                                      # 美股手寫評分不在解讀內
        self.assertNotIn("00631L", h.split("同時買好幾檔")[1] if "同時買好幾檔" in h else h)
        self.assertIn("2330 台積電 (56.8%)", h)
        self.assertIn("2330 台積電 (63.2%)", h)
        self.assertIn("重疊", h)                                        # 0050 與 0052 兩兩重疊
        self.assertIn("基準日 2026-11-20", h)
        self.assertIn("約 −15.4%", h)                                   # 存續期 × 1%
        self.assertIn("4.85%", h)                                       # 美債 10Y 即時值
        self.assertIn("即時", h)
        self.assertIn("加權指數相對 60 日均線 -12.9%", h)
        self.assertNotIn("<i>", h)

    def test_aum_source_tag_and_change_text(self):
        self.assertIn("手寫", self.o["aumManual"])
        self.assertIn("官方", self.o["aumOfficial"])
        self.assertIn("2026-11-27", self.o["aumOfficial"])
        self.assertEqual(self.o["aumChangeNull"], "近 1 月變化：累積中")     # null 不可顯示成 +null%
        self.assertEqual(self.o["aumChangeNum"], "近 1 月 +11.1%")
        self.assertEqual(self.o["aumChangeNeg"], "近 1 月 -2.5%")

    def test_plain_reading_without_data_does_not_invent_text(self):
        h = self.o["plainEmpty"]
        self.assertEqual(h.count("目前沒有足夠的即時資料可以解讀"), 4)
        self.assertNotIn("沒有任何一檔", h)                             # 沒資料時不可宣稱「沒有集中風險」
        self.assertNotIn("NaN", h)

    def test_global_env_without_data_says_no_data_instead_of_guessing(self):
        h = self.o["sec1empty"]
        self.assertIn("無資料", h)
        self.assertNotIn("NaN", h)
        self.assertNotIn("undefined", h)

    def test_sparkline(self):
        self.assertIn("<polyline", self.o["spark"])
        self.assertEqual(self.o["sparkEmpty"], "")


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過桑基圖標籤與未評分方塊測試")
class TestSankeyLabelsAndUnscoredTiles(unittest.TestCase):
    DRIVER = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const dir = process.argv[1];
const stubs = {};
function el(id) {
  return stubs[id] || (stubs[id] = { id, innerHTML: '', textContent: '', style: {}, value: '5', classList: { toggle() {} }, parentNode: { insertBefore(n) { stubs[n.id] = n; } }, setAttribute() {} });
}
const ctx = { console, window: {}, sessionStorage: { getItem: () => null, setItem() {} },
  document: { getElementById: el, createElement: () => ({ style: {} }), querySelectorAll: () => [] } };
vm.createContext(ctx);
for (const f of ['01-core.js', '06-heatmap-timeline.js', '23-live-sankey.js']) vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
const run = c => vm.runInContext(c, ctx);
const out = {};

// 桑基圖：一個大產業 + 八個極小的產業 (節點很矮，標籤原本會疊在一起)
const inds = [{ id: 'BIG', name: '大產業', flows: { foreign: -100, itc: 0, dealer: 0 }, net: -100, buy: 0, sell: 100, turnover: 1, coverage: 1, companies: 9 }];
for (let k = 0; k < 8; k++) inds.unshift({ id: 'S' + k, name: '小' + k, flows: { foreign: 0.5 + k * 0.1, itc: 0, dealer: 0 }, net: 0.5, buy: 0.5, sell: 0, turnover: 1, coverage: 1, companies: 9 });
ctx.__ls = { available: true, as_of: '2026-11-27', unit: '億元', note: 'n',
  institutions: [{ key: 'foreign', label: '外資', buy: 6, sell: 100, net: -94 }, { key: 'itc', label: '投信', buy: 0, sell: 0, net: 0 }, { key: 'dealer', label: '自營商', buy: 0, sell: 0, net: 0 }], industries: inds };
run("STATE = { live_sankey: __ls }; renderLiveSankey()");
const svg = el('liveSankeyContainer').innerHTML;
out.labelYs = [...svg.matchAll(/<text x="5\d\d(?:\.\d+)?" y="([\d.]+)" font-size="12.5"/g)].map(m => +m[1]);
out.viewH = +svg.match(/viewBox="0 0 \d+ (\d+)"/)[1];

// 熱度圖：未評分的產業 (score_source = seed) 仍有即時營收與相對強弱 → 不可顯示手寫的舊數字
ctx.__inds = [{ industry_id: 'IND_BIO_RETAIL', industry_name: '生技', total_weighted_score: null, rotation_state: 'INSUFFICIENT_DATA', score_source: 'seed',
  rev_yoy_pct: 8.4, rel_strength_20d: 0.5, rel_strength_60d: null, as_of_date: '2026-11-21', representative_companies: [], live_agg: {},
  live_metrics: { yoy: 58.9, rs_pct: -6.62, rs_days: 6, foreign_billion: 0, itc_billion: 0, dealer_billion: 0, inst_net_billion: 0, inst_ratio_pct: 0, price_coverage: 1, companies: 497, turnover_billion: 1 } }];
run("STATE = { industries: __inds, live_top_companies: [{ data_ym: '11510' }] }; renderIndustryHeatmap()");
const tile = el('industryHeatmapGrid').innerHTML.split('class="heat-tile').find(t => t.includes('生技醫療')) || '';
out.tile = tile;
console.log(JSON.stringify(out));
"""

    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", cls.DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_industry_labels_never_overlap(self):
        ys = self.o["labelYs"]
        self.assertEqual(len(ys), 9)
        for a, b in zip(ys, ys[1:]):
            self.assertGreaterEqual(b - a, 14.9, "標籤垂直間距不足，會互相重疊")
        self.assertGreater(self.o["viewH"], ys[-1])               # 畫布高度要容納被往下推的最後一個標籤

    def test_unscored_tile_shows_live_numbers_not_handwritten_ones(self):
        t = self.o["tile"]
        self.assertIn("+58.9%", t)                                 # 即時營收年增，不是手寫的 +8.4%
        self.assertNotIn("+8.4%", t)
        self.assertIn("近 6 日相對大盤", t)
        self.assertNotIn("20 日相對強弱", t)
        self.assertNotIn("+0.5%", t)
        self.assertIn("觀察中", t)                                  # 仍然不評分
        self.assertIn("異質混合・不單獨評分", t)


class TestEtfForwardRender(unittest.TestCase):
    DRIVER = r"""
const fs = require('fs'), path = require('path'), vm = require('vm');
const dir = process.argv[1];
const stubs = {};
function el(id) { return stubs[id] || (stubs[id] = { id, innerHTML: '', textContent: '', style: {}, parentNode: { insertBefore(n) { stubs[n.id] = n; } } }); }
const ctx = { console, window: {}, document: { getElementById: el, createElement: () => ({ style: {} }), querySelectorAll: () => [] } };
vm.createContext(ctx);
for (const f of ['01-core.js', '24-etf-forward.js']) vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
const run = c => vm.runInContext(c, ctx);
const out = {};
const hr = (h, matured) => ({ horizon: h, matured_signals: matured, pending_signals: 4, matured_dates: matured ? 1 : 0, enough_for_rates: false, enough_for_ic: false,
  trading_days_needed: matured ? 0 : 3, ic: null, levels: matured ? [{ level: 'LEVEL 4', label: '條件相對有利', n: 2, mean_rel_pct: 1.5, hit_rate_pct: 100, hit_definition: '超額報酬 > 0' }] : [] });
const base = { available: true, snapshot_days: 3, first_snapshot: '2026-11-25', last_snapshot: '2026-11-27', etf_count: 20, benchmark: '發行量加權股價指數',
  min_signals: 30, min_dates: 20, caveats: ['<b>c</b>'], index_trading_days_after_first_snapshot: 2 };
run("STATE = {}; renderEtfForward()");                      // 沒有資料也不可爆
out.noData = el('etfForwardContainer').innerHTML;
ctx.__a = Object.assign({}, base, { any_matured: false, models: { B: { signal_count: 8, horizon_results: [hr(5, 0), hr(10, 0), hr(20, 0)] }, A: { signal_count: 8, horizon_results: [hr(5, 0), hr(10, 0), hr(20, 0)] } } });
run("STATE = { etf_forward: __a }; renderEtfForward()");
out.pending = el('etfForwardContainer').innerHTML;
ctx.__b = Object.assign({}, base, { any_matured: true, models: { B: { signal_count: 8, horizon_results: [hr(5, 2), hr(10, 0), hr(20, 0)] }, A: { signal_count: 8, horizon_results: [hr(5, 0), hr(10, 0), hr(20, 0)] } } });
run("STATE = { etf_forward: __b }; renderEtfForward()");
out.matured = el('etfForwardContainer').innerHTML;
console.log(JSON.stringify(out));
"""

    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", cls.DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_no_data_shows_placeholder(self):
        self.assertIn("尚無 ETF 評分快照", self.o["noData"])

    def test_pending_state_shows_no_fake_numbers(self):
        h = self.o["pending"]
        self.assertIn("累積中：尚無成熟樣本", h)
        self.assertIn("沒有命中率", h)
        self.assertNotIn("命中率</th>", h)                          # 沒有成熟訊號就不畫結果表
        self.assertIn("還需約 3 個交易日", h)

    def test_matured_state_shows_results_with_insufficient_warning(self):
        h = self.o["matured"]
        self.assertIn("條件相對有利", h)
        self.assertIn("100%", h)
        self.assertIn("樣本不足，僅供觀察", h)

    def test_caveats_are_escaped(self):
        self.assertNotIn("<b>c</b>", self.o["pending"])


class TestStaleBanner(unittest.TestCase):
    DRIVER = r"""
const fs = require('fs'), path = require('path'), vm = require('vm');
const dir = process.argv[1];
const stubs = {};
const hdr = { parentNode: { insertBefore(n) { stubs[n.id] = n; } } };
function el(id) { return stubs[id] || null; }
const ctx = { console, window: {}, document: { getElementById: el, createElement: () => ({ style: {} }), querySelector: () => hdr, querySelectorAll: () => [] } };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '01-core.js'), 'utf8'), ctx, { filename: '01-core.js' });
const run = c => vm.runInContext(c, ctx);
const out = {};
const d = (y, m, dd) => `new Date(${y}, ${m - 1}, ${dd})`;
out.bd = {
  sameDay: run(`businessDaysBetween('2026-11-27', ${d(2026, 11, 27)})`),
  overWeekend: run(`businessDaysBetween('2026-11-27', ${d(2026, 11, 30)})`),           // 週五 → 下週一 = 1
  fullWeek: run(`businessDaysBetween('2026-11-20', ${d(2026, 11, 27)})`),              // 5
  future: run(`businessDaysBetween('2026-12-01', ${d(2026, 11, 27)})`),
  bad: run(`businessDaysBetween('abc', ${d(2026, 11, 27)})`),
};
const prov = (dates, st) => `{ source_status: [${dates.map((x, i) => `{ label: 'S${i}', data_date: '${x}', status: '${st || 'OK'}' }`).join(',')}] }`;
function banner(p, gen, now) {
  run(`STATE = { data_provenance: ${p}, generated_at: '${gen}' }; renderStaleBanner(${now})`);
  return el('staleBanner') ? { shown: el('staleBanner').style.display !== 'none', html: el('staleBanner').innerHTML } : { shown: false, html: '' };
}
out.fresh = banner(prov(['2026-11-27', '2026-11-26']), '2026-11-27 20:00:00 (UTC+8)', d(2026, 11, 30));
out.stale = banner(prov(['2026-11-20', '2026-11-19']), '2026-11-20 20:00:00 (UTC+8)', d(2026, 11, 30));
out.failed = banner(`{ source_status: [{ label: '<b>MOPS</b>', data_date: '2026-11-27', status: 'FAILED' }] }`, '2026-11-27 20:00:00 (UTC+8)', d(2026, 11, 30));
out.fresh2 = banner(prov(['2026-11-27']), '2026-11-27 20:00:00 (UTC+8)', d(2026, 11, 30));     // 同一個橫幅元素要能收起
out.noSources = banner('{ source_status: [] }', '2026-11-10 20:00:00 (UTC+8)', d(2026, 11, 30));  // 沒有來源狀態 → 以產生時間判斷
console.log(JSON.stringify(out));
"""

    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["node", "-e", cls.DRIVER, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout)

    def test_business_days(self):
        bd = self.o["bd"]
        self.assertEqual((bd["sameDay"], bd["overWeekend"], bd["fullWeek"], bd["future"]), (0, 1, 5, 0))
        self.assertIsNone(bd["bad"])

    def test_fresh_data_shows_no_banner(self):
        self.assertFalse(self.o["fresh"]["shown"])

    def test_stale_data_shows_banner_with_dates(self):
        s = self.o["stale"]
        self.assertTrue(s["shown"])
        self.assertIn("2026-11-20", s["html"])
        self.assertIn("6 個營業日", s["html"])
        self.assertIn("連假", s["html"])

    def test_failed_source_shows_banner_and_escapes_label(self):
        f = self.o["failed"]
        self.assertTrue(f["shown"])
        self.assertIn("擷取失敗", f["html"])
        self.assertNotIn("<b>MOPS</b>", f["html"])

    def test_banner_hides_again_when_data_is_fresh(self):
        self.assertFalse(self.o["fresh2"]["shown"])

    def test_falls_back_to_generated_at(self):
        self.assertTrue(self.o["noSources"]["shown"])


class TestInlineHandlersDefined(unittest.TestCase):
    ALLOWED = {"alert", "confirm", "parseInt", "parseFloat", "String", "Number", "Boolean"}

    def test_every_inline_handler_function_exists(self):
        with open(os.path.join(ROOT, "frontend", "index.html"), encoding="utf-8") as f:
            html = f.read()
        js = ""
        for path in sorted(glob.glob(os.path.join(JS_DIR, "*.js"))):
            with open(path, encoding="utf-8") as f:
                js += f.read() + "\n"
        defined = set(re.findall(r"(?:^|\n)\s*(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", js))
        defined |= set(re.findall(r"(?:^|\n)(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\(|function)", js))

        missing = {}
        for m in re.finditer(r'\bon(?:click|change|input|keydown|keyup|submit)="([^"]*)"', html):
            handler = m.group(1)
            for name in re.findall(r"(?<![\w.$])([A-Za-z_$][\w$]*)\s*\(", handler):
                if name not in defined and name not in self.ALLOWED:
                    missing.setdefault(name, handler[:60])
        self.assertEqual(missing, {}, "index.html 的 inline 事件處理器呼叫了未定義的函式")


class TestToastAndHashNavigation(unittest.TestCase):
    def test_hash_resolution_and_toast_fallback(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const dir = process.argv[1];
const els = {};
const mk = (id) => ({ id, className: '', style: {}, textContent: '', innerHTML: '', value: '', children: [], attributes: {}, parentNode: null,
  get firstChild() { return this.children[0] || null; },
  setAttribute(k, v) { this.attributes[k] = v; },
  appendChild(c) { c.parentNode = this; this.children.push(c); if (c.id) els[c.id] = c; },
  removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; } } });
['btnModeA','btnModeB','btnModeC','btnModeETF','btnModePORT','layer1MapSection','layer2AnalysisSection',
 'proResearchSection','etfDecisionCenterSection','paperPortfolioPageSection'].forEach(id => { els[id] = mk(id); });
let alerted = [];
let replaced = null;
const body = mk('body');
const doc = { getElementById: (id) => els[id] || null, body: null, createElement: (t) => mk(t) };
const ctx = {
  console,
  document: doc,
  location: { hash: '#portfolio', protocol: 'https:' },
  history: { replaceState: (_s, _t, u) => { replaced = u; } },
  alert: (m) => alerted.push(m),
  setTimeout: () => 0, clearTimeout,
};
ctx.window = { scrollTo() {} };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '01-core.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '03-navigation.js'), 'utf8'), ctx);
const resolved = ctx.resolveInitialModeFromHash();
ctx.setAppMode('ETF', { skipScroll: true });
ctx.notifyUser('測試通知', 'info');
doc.body = body;
ctx.notifyUser('DOM Toast', 'success');
const stack = els['toastStackContainer'];
const toastCountAfterAdd = stack ? stack.children.length : 0;
const toastId = stack && stack.children[0] ? stack.children[0].id : '';
if (toastId) ctx.dismissToast(toastId);
const toastCountAfterDismiss = stack ? stack.children.length : -1;
const appMode = vm.runInContext('APP_MODE', ctx);
console.log(JSON.stringify({ resolved, appMode, replaced, alerted, toastCountAfterAdd, toastCountAfterDismiss }));
"""
        r = subprocess.run(["node", "-e", script, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["resolved"], "PORT")
        self.assertEqual(out["appMode"], "ETF")
        self.assertEqual(out["replaced"], "#etf")
        self.assertEqual(out["alerted"], ["測試通知"])
        self.assertEqual(out["toastCountAfterAdd"], 1)
        self.assertEqual(out["toastCountAfterDismiss"], 0)

    def test_ticker_strip_and_subtabs(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const dir = process.argv[1];
const els = {};
const mk = (id) => {
  const cls = new Set();
  return {
    id, style: {}, textContent: '', innerHTML: '', value: '',
    classList: {
      toggle(c, force) { force ? cls.add(c) : cls.delete(c); },
      contains(c) { return cls.has(c); }
    },
    hasActive() { return cls.has('active'); }
  };
};
['marketTickerStrip',
 'anSubTab_POOLS','anSubTab_RANKINGS','anSubTab_HISTORY',
 'anSubPanel_POOLS','anSubPanel_RANKINGS','anSubPanel_HISTORY',
 'etfSubTab_LIST','etfSubTab_OVERVIEW','etfSubTab_CHARTS','etfSubTab_AI',
 'etfSubPanel_LIST','etfSubPanel_OVERVIEW','etfSubPanel_CHARTS','etfSubPanel_AI'
].forEach(id => { els[id] = mk(id); });
const ctx = {
  console,
  document: { getElementById: (id) => els[id] || null },
  location: { hash: '', protocol: 'https:' },
  setTimeout, clearTimeout,
};
ctx.window = {};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '01-core.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '03-navigation.js'), 'utf8'), ctx);
vm.runInContext(`STATE = {
  generated_at: '2026-12-19 00:15:00 <xss>',
  live_indices: [
    { index_name: '發行量加權股價指數', trade_date: '1151120', close_index: 36033.29, change_pct: -6.23 },
    { index_name: '發行量加權股價指數', trade_date: '1151218', close_index: 38437.38, change_pct: 0.44 }
  ],
  etf_center: { etfs: [{ etf_code: '0050', live: { last_date: '2026-12-18', last_close: 90.0, change_pct: 0.06 } }] },
  institutional_flows: [
    { period_type: 'DAILY', period_label: '2026-12-18 (TWSE BFI82U)', release_date: '2026-12-18', total_3insti_billion: 214.7 },
    { period_type: 'DAILY', period_label: '2026-11-19', total_3insti_billion: -256.9 }
  ],
  macro_latest: [{ metric_code: 'US_10Y_YIELD', period_covered: '2026-12-16', cleaned_value: 4.9 }],
  paper_portfolio: { state: { totals: { total_nav_twd: 995942, cum_return_pct: -0.41 } } }
};`, ctx);
ctx.renderMarketTickerStrip();
ctx.switchAnalysisSubTab('RANKINGS');
ctx.switchEtfSubTab('AI');
console.log(JSON.stringify({
  tickerHtml: els.marketTickerStrip.innerHTML,
  anPools: els.anSubPanel_POOLS.hasActive(),
  anRankings: els.anSubPanel_RANKINGS.hasActive(),
  etfList: els.etfSubPanel_LIST.hasActive(),
  etfAi: els.etfSubPanel_AI.hasActive(),
}));
"""
        r = subprocess.run(["node", "-e", script, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertIn("38,437.38", out["tickerHtml"])
        self.assertIn("+0.44%", out["tickerHtml"])
        self.assertNotIn("36,033.29", out["tickerHtml"])
        self.assertIn("0050", out["tickerHtml"])
        self.assertIn("90.00", out["tickerHtml"])
        self.assertIn("+214.7", out["tickerHtml"])
        self.assertNotIn("-256.9", out["tickerHtml"])
        self.assertIn("4.90%", out["tickerHtml"])
        self.assertIn("995,942", out["tickerHtml"])
        self.assertNotIn("<xss>", out["tickerHtml"])
        self.assertFalse(out["anPools"])
        self.assertTrue(out["anRankings"])
        self.assertFalse(out["etfList"])
        self.assertTrue(out["etfAi"])

    def test_command_palette_search_and_execute(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const dir = process.argv[1];
const els = {};
const mk = (id) => {
  const cls = new Set();
  return {
    id, style: {}, textContent: '', innerHTML: '', value: '',
    classList: {
      add(c) { cls.add(c); },
      remove(c) { cls.delete(c); },
      contains(c) { return cls.has(c); }
    },
    isOpen() { return cls.has('open'); },
    scrollIntoView() {}
  };
};
['cmdPaletteBackdrop', 'cmdPaletteModal', 'cmdPaletteInput', 'cmdPaletteResults', 'liveCompanySearch'].forEach(id => { els[id] = mk(id); });
let jumpedMode = null, jumpedEtf = null, jumpedPro = null, renderedLive = false;
const ctx = {
  console,
  document: { getElementById: (id) => els[id] || null },
  setTimeout, clearTimeout,
  setAppMode: (m) => { jumpedMode = m; },
  jumpToEtfCard: (c) => { jumpedEtf = c; },
  jumpToProTab: (t) => { jumpedPro = t; },
  renderLiveTopCompanies: () => { renderedLive = true; },
};
ctx.window = {};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '01-core.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '26-command-palette.js'), 'utf8'), ctx);
vm.runInContext(`STATE = {
  etf_center: { etfs: [{ etf_code: '0050', etf_name: '元大台灣50<script>', listing_market: 'TW', close_price: 90, total_score_a_long_term: 75, total_score_b_short_mid: 68, conclusion_a_long_term: '適合進一步研究', holdings: [] }] },
  live_top_companies: [{ company_code: '2330', company_name: '台積電', market_type: 'TWSE', official_industry: '半導體業', rev_yoy_pct: 59.7, pe_ratio: 22.1 }],
  industries: [{ industry_id: 'IND_SEMI', industry_name: '晶圓代工', major_category: '科技', total_weighted_score: 88, rotation_state: 'A', representative_companies: ['2330'] }]
};`, ctx);

ctx.openCommandPalette();
const isOpenBefore = els.cmdPaletteModal.isOpen();
ctx.onCommandSearchInput('0050');
const etfResultHtml = els.cmdPaletteResults.innerHTML;
ctx.executeCommandItem(0);
const isOpenAfter = els.cmdPaletteModal.isOpen();

ctx.openCommandPalette();
ctx.onCommandSearchInput('2330');
ctx.executeCommandItem(0);

console.log(JSON.stringify({
  isOpenBefore,
  isOpenAfter,
  etfResultHtml,
  jumpedMode,
  jumpedEtf,
  jumpedPro,
  renderedLive,
  companySearchVal: els.liveCompanySearch.value,
}));
"""
        r = subprocess.run(["node", "-e", script, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["isOpenBefore"])
        self.assertFalse(out["isOpenAfter"])
        self.assertIn("0050", out["etfResultHtml"])
        self.assertNotIn("<script>", out["etfResultHtml"])
        self.assertEqual(out["jumpedMode"], "C")
        self.assertEqual(out["jumpedEtf"], "0050")
        self.assertEqual(out["jumpedPro"], "pro-companies")
        self.assertTrue(out["renderedLive"])
        self.assertEqual(out["companySearchVal"], "2330")

    def test_paper_portfolio_trade_reasons_and_log_filter(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const dir = process.argv[1];
const container = { innerHTML: '', style: {} };
const ctx = {
  console,
  API_MODE: 'snapshot',
  location: { protocol: 'https:' },
  document: { getElementById: (id) => (id === 'paperPortfolioContainer' ? container : null) },
  setTimeout: () => 0,
  clearTimeout: () => {},
  fetch: () => Promise.resolve({ ok: false }),
};
ctx.window = {};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '01-core.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '25-paper-portfolio.js'), 'utf8'), ctx);
vm.runInContext(`STATE = {
  etf_center: { etfs: [{ etf_code: '0050', etf_name: '元大台灣50', listing_market: 'TW', close_price: 90, live: { last_close: 90, curve: [] } }] },
  paper_portfolio: {
    state: {
      initial_capital_twd: 1000000,
      cash_twd: 697742,
      pending_high_div_cash_twd: 0,
      last_decision_date: '2026-12-18',
      last_action: 'BUY',
      holdings: { '0050': { ticker: '0050', name: '元大台灣50', asset_type: 'ETF', shares: 2000, avg_cost: 91.1, last_price: 90.0, market_value_twd: 180000, weight_pct: 18.0, unrealized_pnl_twd: -2200, unrealized_pnl_pct: -1.2 } },
      totals: { as_of_date: '2026-12-18', total_nav_twd: 995942, cum_return_pct: -0.41, alpha_vs_0050_pct: 0.88, total_fees_paid_twd: 258, total_tax_paid_twd: 0, total_dividends_twd: 0 },
      benchmark_0050: { nav_twd: 987081, return_pct: -1.29 },
      policy: { core_universe: ['0050', '00713'], excluded_tickers: ['00406A'] },
    },
    logs: [
      { date: '2026-12-18', action: 'HOLD', ticker: '-', name: '續抱觀望', shares: 0, price: 0, fee: 0, tax: 0, total_nav: 995942, cum_return_pct: -0.41, benchmark_0050_nav: 987081, benchmark_0050_return_pct: -1.29, decision_source: 'rule_cloud', reason: '無再平衡需求續抱理由ABC' },
      { date: '2026-12-10', action: 'BUY', ticker: '0050', name: '元大台灣50', shares: 2000, price: 91.1, gross_amount: 182200, fee: 156, tax: 0, total_nav: 999742, cum_return_pct: -0.03, benchmark_0050_nav: 999145, benchmark_0050_return_pct: -0.09, decision_source: 'rule_cloud', reason: '建立市值核心底倉理由XYZ' },
    ],
    curve: { dates: ['2026-12-10', '2026-12-18'], portfolio_ret_pct: [-0.03, -0.41], benchmark_ret_pct: [-0.09, -1.29] },
    taiex_series: [['2026-12-10', 38000], ['2026-12-18', 38437.38]],
    risk_metrics: { sample_days: 2, rebalance_alerts: [] },
  }
};`, ctx);

ctx.renderPaperPortfolio();
const htmlAll = container.innerHTML;
const srcLabel = ctx.ppSourceLabel('rule_cloud');
const csvOut = ctx.buildPaperPortfolioCsv([
  { date: '2026-12-18', action: 'HOLD', ticker: '-', name: '續抱觀望', shares: 0, price: 0, gross_amount: 0, fee: 0, tax: 0, net_cash_flow: 0, cash_after: 697742, total_nav: 995942, cum_return_pct: -0.41, benchmark_0050_nav: 987081, benchmark_0050_return_pct: -1.29, alpha_pct: 0.88, decision_source: 'rule_cloud', reason: '續抱,測試"引號"' },
  { date: '2026-12-10', action: 'BUY', ticker: '0050', name: '元大台灣50', shares: 2000, price: 91.1, gross_amount: 182200, fee: 156, tax: 0, net_cash_flow: -182356, cash_after: 817644, total_nav: 999742, cum_return_pct: -0.03, benchmark_0050_nav: 999145, benchmark_0050_return_pct: -0.09, alpha_pct: 0.06, decision_source: 'rule_cloud', reason: '首筆買進' },
]);
ctx.setPpLogFilter('TRADES');
const htmlTrades = container.innerHTML;
console.log(JSON.stringify({ htmlAll, htmlTrades, srcLabel, csvOut }));
"""
        r = subprocess.run(["node", "-e", script, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["srcLabel"], "自動量化經理")
        self.assertIn("ppTradeReasonsCard", out["htmlAll"])
        self.assertIn("ppAllocCard", out["htmlAll"])
        self.assertIn("exportPaperPortfolioCsv", out["htmlAll"])
        self.assertIn("ppMarketTooltip", out["htmlAll"])
        self.assertIn("ppCurveTooltip", out["htmlAll"])
        self.assertIn("買入理由：", out["htmlAll"])
        self.assertIn("建立市值核心底倉理由XYZ", out["htmlAll"])
        self.assertIn("自動量化經理", out["htmlAll"])
        self.assertIn("無再平衡需求續抱理由ABC", out["htmlAll"])
        self.assertTrue(out["csvOut"].startswith("\ufeffdate,action,ticker"))
        self.assertLess(out["csvOut"].index("2026-12-10"), out["csvOut"].index("2026-12-18"))
        self.assertIn('"續抱,測試""引號"""', out["csvOut"])
        # Filter TRADES should hide HOLD row inside #ppLogCard
        self.assertNotIn("無再平衡需求續抱理由ABC", out["htmlTrades"])
        self.assertIn("建立市值核心底倉理由XYZ", out["htmlTrades"])

    def test_paper_portfolio_v2_policy_panel_and_form_submission(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const dir = process.argv[1];
const els = {};
const mk = (id, val = '') => (els[id] = { id, innerHTML: '', textContent: '', value: String(val), disabled: false, style: {} });
mk('paperPortfolioContainer');
mk('ppPolBandProfile', 'wide');
mk('ppPolRegimeTilt', 'defensive');
mk('ppPolCooldown', '45');
mk('ppPolMinTrade', '80000');
mk('ppPolMinDrift', '7.5');
mk('ppPolDivThreshold', '2500');
mk('ppPolTsmcWarn', '48');
mk('ppPolicyStatus');
mk('ppPolicySubmitBtn');

let posted = [];
let mockResp = { status: 200, ok: true, json: async () => ({ status: 'ok', v2_config: { band_profile: 'wide', regime_tilt: 'defensive', cooldown_trading_days: 45, min_trade_amount_twd: 80000 }, risk_metrics: { tsmc_lookthrough_pct: 47.2, rebalance_alerts: [] } }) };
let rerendered = 0;

const ctx = {
  console,
  API_MODE: 'live',
  location: { protocol: 'http:' },
  document: { getElementById: (id) => els[id] || null },
  setTimeout: () => 0,
  clearTimeout: () => {},
  fetch: () => Promise.resolve({ ok: false }),
  renderAll: () => { rerendered += 1; },
  setAppMode: () => {},
};
ctx.window = {};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '01-core.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '25-paper-portfolio.js'), 'utf8'), ctx);
ctx.apiPost = async (p, b) => { posted.push({ path: p, body: b }); return mockResp; };

vm.runInContext(`STATE = {
  generated_at: '2027-01-02 10:00:00',
  etf_center: { etfs: [] },
  paper_portfolio: {
    state: {
      initial_capital_twd: 1000000,
      cash_twd: 184962,
      pending_high_div_cash_twd: 2500,
      last_decision_date: '2026-12-31',
      last_action: 'HOLD',
      holdings: {
        '0050': { ticker: '0050', name: '元大台灣50', asset_type: 'ETF', shares: 3900, avg_cost: 90.64, last_price: 90.9, market_value_twd: 354510, weight_pct: 35.1, unrealized_pnl_twd: 1008, unrealized_pnl_pct: 0.29 },
        '2330': { ticker: '2330', name: '台積電<xss>', asset_type: 'STOCK', shares: 80, avg_cost: 2066.76, last_price: 2150.0, market_value_twd: 172000, weight_pct: 17.03, unrealized_pnl_twd: 6659, unrealized_pnl_pct: 4.03 },
      },
      totals: { as_of_date: '2026-12-31', total_nav_twd: 1010012, cum_return_pct: 1.0, alpha_vs_0050_pct: 1.3, total_fees_paid_twd: 698, total_tax_paid_twd: 0, total_dividends_twd: 2500 },
      benchmark_0050: { nav_twd: 996951, return_pct: -0.3 },
      policy: {
        core_universe: ['0050', '0052', '2330', '00713', '0056'],
        excluded_tickers: ['00406A'],
        v2_config: { mode: 'v2_flexible_full', band_profile: 'standard', regime_tilt: 'auto', cooldown_trading_days: 30, min_trade_amount_twd: 60000, min_drift_pct: 6.0, dividend_reinvest_threshold_twd: 3000, tsmc_soft_warning_pct: 45.0, high_div_mix: { '00713': 0.7, '0056': 0.3 }, keep_legacy_2330: true },
      },
    },
    v2_config: { mode: 'v2_flexible_full', band_profile: 'standard', regime_tilt: 'auto', cooldown_trading_days: 30, min_trade_amount_twd: 60000, min_drift_pct: 6.0, dividend_reinvest_threshold_twd: 3000, tsmc_soft_warning_pct: 45.0, high_div_mix: { '00713': 0.7, '0056': 0.3 }, keep_legacy_2330: true },
    v2_diagnostics: {
      categories: {
        market_cap: { min_pct: 30, neutral_pct: 47.5, max_pct: 65, current_pct: 35.1, target_pct: 47.5, market_value_twd: 354510 },
        semi_core: { min_pct: 10, neutral_pct: 22.5, max_pct: 40, current_pct: 17.03, target_pct: 22.5, market_value_twd: 172000 },
        high_div: { min_pct: 15, neutral_pct: 30, max_pct: 45, current_pct: 29.55, target_pct: 30.0, market_value_twd: 298540 },
      },
      regime: { label: '中性均衡', effective_regime_score: 0.05, target_weights: { market_cap: 47.5, semi_core: 22.5, high_div: 30.0 } },
      tsmc_lookthrough: { tsmc_lookthrough_pct: 46.8, soft_warning_pct: 45.0, orange_warning_pct: 52.0, warning_level: 'yellow', warning_label: '黃燈軟警戒', breakdown: [{ ticker: '0050', holding_weight_pct: 35.1, tsmc_weight_in_holding_pct: 56.8, contribution_pct: 19.94 }] },
      bfi82u_shadow: { active_in_weights: false, foreign_5d_bil: -42.5, shadow_score: -0.71 },
    },
    logs: [],
    curve: { dates: [], portfolio_ret_pct: [], benchmark_ret_pct: [] },
    taiex_series: [],
    risk_metrics: { sample_days: 1, tsmc_lookthrough_pct: 46.8, tsmc_warning_level: 'yellow', rebalance_alerts: [] },
  }
};`, ctx);

(async () => {
  ctx.renderPaperPortfolio();
  const renderedHtml = els.paperPortfolioContainer.innerHTML;
  const goodForm = ctx.collectPaperPortfolioPolicyForm();

  // 測試越界表單攔截
  els.ppPolCooldown.value = '99';
  const badForm = ctx.collectPaperPortfolioPolicyForm();
  els.ppPolCooldown.value = '45';

  // 1) 本機 200 即時生效
  await ctx.submitPaperPortfolioPolicy();
  const localStatusText = els.ppPolicyStatus.textContent;

  // 2) 雲端 202 Actions 排程回饋
  mockResp = { status: 202, ok: true, json: async () => ({ status: 'accepted', async: true, message: '已送出至 GitHub Actions 更新 <script>safe</script>' }) };
  await ctx.submitPaperPortfolioPolicy();
  const cloudStatusHtml = els.ppPolicyStatus.innerHTML;

  console.log(JSON.stringify({ renderedHtml, goodForm, badForm, posted, rerendered, localStatusText, cloudStatusHtml }));
})();
"""
        r = subprocess.run(["node", "-e", script, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        html = out["renderedHtml"]
        self.assertIn("ppV2PolicyCard", html)
        self.assertIn("ppTsmcLookthroughBox", html)
        self.assertIn("ppPolicyForm", html)
        self.assertIn("彈性滿倉配置與風控設定（v2 Policy）", html)
        self.assertIn("黃燈軟警戒", html)
        self.assertIn("Shadow 觀察", html)
        self.assertNotIn("<xss>", html)
        self.assertTrue(out["goodForm"]["ok"])
        self.assertEqual(out["goodForm"]["payload"]["band_profile"], "wide")
        self.assertEqual(out["goodForm"]["payload"]["cooldown_trading_days"], 45)
        self.assertFalse(out["badForm"]["ok"])
        self.assertEqual(out["posted"][0]["path"], "/api/paper_portfolio/policy")
        self.assertEqual(out["rerendered"], 1)
        self.assertIn("已套用 v2 Policy 設定", out["localStatusText"])
        self.assertIn("GitHub Actions", out["cloudStatusHtml"])
        self.assertNotIn("<script>safe</script>", out["cloudStatusHtml"])

    def test_eight_vital_cards_read_live_macro_and_flows(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const dir = process.argv[1];
const grid = { innerHTML: '', style: {} };
const note = { innerHTML: '', style: {}, textContent: '', id: 'eightVitalSourceNote' };
const ctx = {
  console,
  document: {
    getElementById: (id) => (id === 'eightVitalCardsGrid' ? grid : (id === 'eightVitalSourceNote' ? note : null)),
    createElement: () => ({ style: {}, className: '', innerHTML: '', textContent: '', setAttribute: () => {} }),
  },
  setSourceNote: () => {},
  openVitalCardDrawer: () => {},
  window: {},
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '01-core.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(dir, '04-overview.js'), 'utf8'), ctx);
vm.runInContext(`STATE = {
  live_summary: { total_companies: 1995, total_rev_trillion: 7.12, total_yoy_pct: 48.2 },
  macro_latest: [
    { metric_code: 'TW_NDC_SCORE', period_covered: '2026-10', cleaned_value: 40, revision_version: 'live (官方開放資料)' },
    { metric_code: 'TW_CPI_YOY', period_covered: '2026-10', cleaned_value: 2.15, revision_version: 'live (官方開放資料)' },
    { metric_code: 'TW_M1B_YOY', period_covered: '2026-10', cleaned_value: 7.55, revision_version: 'live (官方開放資料)' },
    { metric_code: 'TW_M2_YOY', period_covered: '2026-10', cleaned_value: 7.11, revision_version: 'live (官方開放資料)' },
    { metric_code: 'TW_M1B_M2_SPREAD', period_covered: '2026-10', cleaned_value: 0.44, revision_version: 'live (官方開放資料)' },
    { metric_code: 'US_10Y_YIELD', period_covered: '2026-12-21', cleaned_value: 5.02, revision_version: 'live (官方開放資料)' },
    { metric_code: 'TW_EXPORT_ORDERS', period_covered: '2026-11', cleaned_value: 1310.5, yoy_pct: 62.4, revision_version: 'live (官方開放資料)' },
    { metric_code: 'TW_FIVE_BANK_MORTGAGE', period_covered: '2026-10', cleaned_value: 745.2, revision_version: 'live (官方開放資料)' },
  ],
  macro_series: {
    TW_NDC_SCORE: [{ cleaned_value: 38 }, { cleaned_value: 39 }, { cleaned_value: 40 }],
    US_10Y_YIELD: [{ cleaned_value: 4.8 }, { cleaned_value: 4.95 }, { cleaned_value: 5.02 }],
  },
  institutional_flows: [
    { period_type: 'DAILY', period_label: '2026-12-23', foreign_net_billion: 104.4, itc_net_billion: -10.5, foreign_futures_oi_contracts: -95000, margin_balance_billion: 4200.0 },
    { period_type: 'MONTHLY', period_label: '2026-12', foreign_net_billion: 280.5, itc_net_billion: 120.0 },
  ],
  etf_center: { etfs: [{ etf_code: '0050', listing_market: 'TW', asset_class: '股票', aum_value: 5000 }] },
};`, ctx);
ctx.renderEightVitalCards();
console.log(JSON.stringify({ html: grid.innerHTML }));
"""
        r = subprocess.run(["node", "-e", script, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        html = json.loads(r.stdout)["html"]
        self.assertIn("40分 紅燈", html)
        self.assertIn("M2 +7.11%", html)
        self.assertIn("M1B &gt; M2 黃金交叉", html)
        self.assertIn("美債10Y 5.02%", html)
        self.assertIn("1,311億美元", html)
        self.assertIn("1,310.5 億美元", html)
        self.assertIn("月買超 281億", html)
        self.assertNotIn("41分 紅燈", html)
        self.assertNotIn("美債10Y 4.97%", html)
        self.assertNotIn("外銷訂單 1,238億美元", html)


class TestHeatmapSectorDeduplication(unittest.TestCase):
    """驗證熱度地圖卡片與後端 14 大產業嚴格一對一對齊，特別是 IND_BIO_RETAIL 僅對應 1 張混合觀察卡。"""

    def _backend_industry_ids(self):
        import sys
        backend_dir = os.path.join(ROOT, "backend")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        from live_pulse import SHORT_NAMES
        return set(SHORT_NAMES.keys())

    def test_source_maps_each_backend_industry_id_once(self):
        src_path = os.path.join(JS_DIR, "06-heatmap-timeline.js")
        with open(src_path, encoding="utf-8") as f:
            src = f.read()
        ids = re.findall(r'id:\s*"(IND_[A-Z0-9_]+)"', src)
        expected = self._backend_industry_ids()
        self.assertEqual(len(expected), 14)
        self.assertEqual(len(ids), 14, f"熱度圖卡片定義數量應為 14，實為 {len(ids)}: {ids}")
        self.assertEqual(len(set(ids)), 14, f"熱度圖卡片存在重複的後端產業 ID: {ids}")
        self.assertEqual(set(ids), expected)
        self.assertEqual(src.count("IND_BIO_RETAIL"), 1, "IND_BIO_RETAIL 在 06-heatmap-timeline.js 中僅應出現 1 次")

    def test_frontend_copy_aligned_with_14_sectors(self):
        checks = {
            os.path.join(ROOT, "frontend", "index.html"): ("14 大產業板塊熱度地圖", ("19 大產業板塊熱度地圖",)),
            os.path.join(JS_DIR, "03-navigation.js"): ("14 產業熱度", ("19 產業熱度",)),
            os.path.join(JS_DIR, "26-command-palette.js"): ("14 產業熱度地圖", ("19 產業熱度地圖",)),
            os.path.join(JS_DIR, "06-heatmap-timeline.js"): ("上方 14 大產業熱度地圖", ("上方 17 宮格熱度地圖",)),
        }
        for path, (must_have, forbidden) in checks.items():
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn(must_have, text, f"{path} 應包含 {must_have}")
            for bad in forbidden:
                self.assertNotIn(bad, text, f"{path} 不應殘留舊文案 {bad}")

    @unittest.skipUnless(shutil.which("node"), "node 未安裝，略過熱度圖卡片去重渲染測試")
    def test_rendered_heatmap_has_14_unique_tiles_and_single_bio_retail_card(self):
        script = r"""
const fs = require('fs'), vm = require('vm'), path = require('path');
const dir = process.argv[1];
const stubs = {};
function el(id) {
  return stubs[id] || (stubs[id] = { id, innerHTML: '', textContent: '', style: {}, parentNode: { insertBefore(n) { stubs[n.id] = n; } } });
}
const ctx = { console, window: {}, document: { getElementById: el, createElement: () => ({ style: {} }), querySelectorAll: () => [] } };
vm.createContext(ctx);
for (const f of ['01-core.js', '06-heatmap-timeline.js']) {
  vm.runInContext(fs.readFileSync(path.join(dir, f), 'utf8'), ctx, { filename: f });
}
ctx.__inds = [
  {
    industry_id: 'IND_BIO_RETAIL',
    industry_name: '生技醫療、電信、觀光餐飲與零售服務',
    total_weighted_score: null,
    rotation_state: 'INSUFFICIENT_DATA',
    score_source: 'excluded_unratable',
    as_of_date: '2026-12-31',
    representative_companies: [
      { ticker: '2412', name: '中華電', role: '電信防禦龍頭' },
      { ticker: '6446', name: '藥華藥', role: '新藥外銷' },
      { ticker: '2727', name: '王品', role: '連鎖餐飲' },
    ],
    live_agg: {},
    live_metrics: { yoy: 12.4, rs_pct: -2.15, rs_days: 20 },
  },
];
vm.runInContext("STATE = { industries: __inds, live_top_companies: [{ data_ym: '11511' }] }; renderIndustryHeatmap();", ctx);
const sectors = ctx.window.__HEATMAP_SECTORS__;
const html = el('industryHeatmapGrid').innerHTML;
const tiles = html.split('class="heat-tile').slice(1);
console.log(JSON.stringify({
  ids: sectors.map(s => s.id),
  tileCount: tiles.length,
  bioTiles: tiles.filter(t => t.includes('生技醫療') || t.includes('觀光') || t.includes('電信零售') || t.includes('零售與電信服務')),
}));
"""
        r = subprocess.run(["node", "-e", script, JS_DIR], capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        expected = self._backend_industry_ids()
        self.assertEqual(len(out["ids"]), 14)
        self.assertEqual(len(set(out["ids"])), 14)
        self.assertEqual(set(out["ids"]), expected)
        self.assertEqual(out["ids"].count("IND_BIO_RETAIL"), 1)
        self.assertEqual(out["tileCount"], 14)
        self.assertEqual(len(out["bioTiles"]), 1, "IND_BIO_RETAIL 只能渲染為 1 張誠實的混合觀察卡")
        bio_tile = out["bioTiles"][0]
        self.assertIn("生技醫療／觀光餐飲／電信零售", bio_tile)
        self.assertIn("異質混合・不單獨評分", bio_tile)
        self.assertIn("觀察中", bio_tile)
        self.assertIn("2412 中華電、6446 藥華藥、2727 王品", bio_tile)
        self.assertIn("+12.4%", bio_tile)
        self.assertIn("-2.15%", bio_tile)


if __name__ == "__main__":
    unittest.main()
