"""
Cloudflare Worker 的準時排程觸發器測試：把 build_worker.py 的範本實際產生成 worker.mjs，
用 Node 搭配假的 fetch 驗證 GitHub workflow_dispatch 的呼叫內容、重試與失敗行為。(沒有 node 時略過)
"""
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DRIVER = r"""
import { pathToFileURL } from 'node:url';
const mod = await import(pathToFileURL(process.argv[2]).href);
const { dispatchSync } = mod;
const logs = [];
const origLog = console.log, origErr = console.error;
console.log = (...a) => logs.push(a.join(' '));
console.error = (...a) => logs.push(a.join(' '));

const ENV = { GH_DISPATCH_TOKEN: 'SECRET-TOKEN-123', GH_REPO: 'owner/repo' };
const res = (status) => ({ status });
function makeFetch(seq) {
  const calls = [];
  const f = async (url, init) => {
    calls.push({ url, init });
    const b = seq[Math.min(calls.length - 1, seq.length - 1)];
    if (b === 'net') throw new Error('network down');
    return res(b);
  };
  f.calls = calls;
  return f;
}
const sleeps = [];
const sleep = async (ms) => { sleeps.push(ms); };
const out = {};

// 1. 未設定權杖 -> 不呼叫 fetch
let f = makeFetch([204]);
out.noToken = { r: await dispatchSync({ GH_REPO: 'owner/repo' }, f, sleep), calls: f.calls.length };
out.noRepo = { r: await dispatchSync({ GH_DISPATCH_TOKEN: 'x' }, f, sleep), calls: f.calls.length };

// 2. 成功：檢查請求內容
f = makeFetch([204]);
out.ok = { r: await dispatchSync(ENV, f, sleep), calls: f.calls.length };
const c = f.calls[0];
out.request = { url: c.url, method: c.init.method, body: c.init.body,
  auth: c.init.headers.Authorization, accept: c.init.headers.Accept, ua: c.init.headers['User-Agent'],
  apiVersion: c.init.headers['X-GitHub-Api-Version'] };

// 3. 自訂 workflow / ref
f = makeFetch([204]);
await dispatchSync({ ...ENV, GH_WORKFLOW: 'other.yml', GH_REF: 'dev' }, f, sleep);
out.custom = { url: f.calls[0].url, body: f.calls[0].init.body };

// 4. 4xx (權杖錯誤) 不重試；429 要重試
f = makeFetch([401]);
out.unauthorized = { r: await dispatchSync(ENV, f, sleep), calls: f.calls.length };
sleeps.length = 0;
f = makeFetch([429, 204]);
out.rateLimited = { r: await dispatchSync(ENV, f, sleep), calls: f.calls.length };

// 5. 5xx 重試，第 3 次成功；退避時間遞增
sleeps.length = 0;
f = makeFetch([500, 502, 204]);
out.retry = { r: await dispatchSync(ENV, f, sleep), calls: f.calls.length, sleeps: sleeps.slice() };

// 6. 一直失敗 (網路錯誤) -> 3 次後放棄
sleeps.length = 0;
f = makeFetch(['net']);
out.allFail = { r: await dispatchSync(ENV, f, sleep), calls: f.calls.length, sleeps: sleeps.slice() };

// 7. scheduled(): 成功 resolve、權限錯誤 reject、未設定時 resolve
async function runScheduled(env, status) {
  const orig = globalThis.fetch;
  globalThis.fetch = async () => res(status);
  let p = null;
  try {
    await mod.default.scheduled({}, env, { waitUntil: (x) => { p = x; } });
    await p;
    return 'resolved';
  } catch (e) { return 'rejected: ' + e.message; }
  finally { globalThis.fetch = orig; }
}
out.scheduledOk = await runScheduled(ENV, 204);
out.scheduledForbidden = await runScheduled(ENV, 403);
out.scheduledNoConfig = await runScheduled({}, 204);

// 8. 既有的私有存取 fetch 處理器仍可用 (未設定密碼時回 503)
const r = await mod.default.fetch(new Request('https://example.com/'), {});
out.fetchHandlerStatus = r.status;

// 9. 權杖不可出現在任何記錄中
out.tokenLeakedInLogs = logs.some((l) => l.includes('SECRET-TOKEN-123'));
console.log = origLog; console.error = origErr;
console.log(JSON.stringify(out));
"""


def _render_worker(tmpdir):
    spec = importlib.util.spec_from_file_location("build_worker", os.path.join(ROOT, "cloudflare", "build_worker.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    path = os.path.join(tmpdir, "worker.mjs")
    with open(path, "w", encoding="utf-8") as f:
        f.write(mod.WORKER_TEMPLATE.replace("__HTML_GZ_B64__", ""))
    return path


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過 Worker 測試")
class TestWorkerDispatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="twfin_worker_")
        worker = _render_worker(cls.tmp)
        driver = os.path.join(cls.tmp, "driver.mjs")
        with open(driver, "w", encoding="utf-8") as f:
            f.write(DRIVER)
        r = subprocess.run(["node", driver, worker], capture_output=True, text=True, encoding="utf-8", timeout=60)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout.strip().splitlines()[-1])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_skips_quietly_without_configuration(self):
        self.assertEqual(self.o["noToken"], {"r": {"ok": False, "skipped": True}, "calls": 0})
        self.assertEqual(self.o["noRepo"]["calls"], 0)

    def test_dispatch_request_is_correct(self):
        self.assertTrue(self.o["ok"]["r"]["ok"])
        rq = self.o["request"]
        self.assertEqual(rq["url"], "https://api.github.com/repos/owner/repo/actions/workflows/deploy_and_update.yml/dispatches")
        self.assertEqual(rq["method"], "POST")
        self.assertEqual(json.loads(rq["body"]), {"ref": "main"})
        self.assertEqual(rq["auth"], "Bearer SECRET-TOKEN-123")
        self.assertEqual(rq["accept"], "application/vnd.github+json")
        self.assertTrue(rq["ua"])                    # GitHub API 要求必須有 User-Agent
        self.assertTrue(rq["apiVersion"])

    def test_workflow_and_ref_overridable(self):
        self.assertIn("/workflows/other.yml/dispatches", self.o["custom"]["url"])
        self.assertEqual(json.loads(self.o["custom"]["body"]), {"ref": "dev"})

    def test_client_errors_are_not_retried_but_rate_limit_is(self):
        self.assertEqual(self.o["unauthorized"]["calls"], 1)
        self.assertFalse(self.o["unauthorized"]["r"]["ok"])
        self.assertEqual(self.o["unauthorized"]["r"]["status"], 401)
        self.assertEqual(self.o["rateLimited"]["calls"], 2)
        self.assertTrue(self.o["rateLimited"]["r"]["ok"])

    def test_server_errors_retry_with_growing_backoff(self):
        self.assertEqual(self.o["retry"]["calls"], 3)
        self.assertTrue(self.o["retry"]["r"]["ok"])
        self.assertEqual(self.o["retry"]["sleeps"], [2000, 4000])

    def test_gives_up_after_three_attempts(self):
        self.assertEqual(self.o["allFail"]["calls"], 3)
        self.assertFalse(self.o["allFail"]["r"]["ok"])
        self.assertEqual(self.o["allFail"]["sleeps"], [2000, 4000])

    def test_scheduled_handler_surfaces_failures(self):
        self.assertEqual(self.o["scheduledOk"], "resolved")
        self.assertTrue(self.o["scheduledForbidden"].startswith("rejected"))   # 讓 Cloudflare 後台顯示失敗
        self.assertEqual(self.o["scheduledNoConfig"], "resolved")              # 未設定不算錯誤

    def test_existing_private_gate_still_works(self):
        self.assertEqual(self.o["fetchHandlerStatus"], 503)

    def test_token_never_logged(self):
        self.assertFalse(self.o["tokenLeakedInLogs"])


class TestWorkerBuildComposesSingleFile(unittest.TestCase):
    """拆分部署後 docs/index.html 只有程式；Worker 只提供一個頁面，所以建置時要把 data.json 內嵌回去"""

    def _load_build_worker(self):
        spec = importlib.util.spec_from_file_location("build_worker_mod", os.path.join(ROOT, "cloudflare", "build_worker.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_compose_inlines_data_json_and_handles_legacy_single_file(self):
        from pathlib import Path
        bw = self._load_build_worker()
        tmp = Path(tempfile.mkdtemp(prefix="twfin_bw_"))
        try:
            bw.DOCS_HTML, bw.DOCS_DATA = tmp / "index.html", tmp / "data.json"
            bw.DOCS_HTML.write_text("<html><!-- twfin-snapshot-slot --><script>app()</script></html>", encoding="utf-8")
            bw.DOCS_DATA.write_text('{"generated_at": "2026-11-26"}', encoding="utf-8")
            html = bw.compose_html().decode("utf-8")
            self.assertIn('id="twfin-snapshot"', html)
            self.assertIn('"generated_at":"2026-11-26"', html)
            self.assertNotIn("twfin-snapshot-slot", html)

            # 舊格式 (資料已內嵌、沒有 data.json)：原樣使用
            legacy = '<html><script id="twfin-snapshot" type="application/json">{"a":1}</script></html>'
            bw.DOCS_HTML.write_text(legacy, encoding="utf-8")
            bw.DOCS_DATA.unlink()
            self.assertEqual(bw.compose_html().decode("utf-8"), legacy)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestWranglerConfig(unittest.TestCase):
    def test_cron_matches_intended_times_and_no_secret_in_file(self):
        with open(os.path.join(ROOT, "cloudflare", "wrangler.toml"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn('"30 8 * * MON-FRI"', text)
        self.assertIn('"0 12 * * MON-FRI"', text)
        self.assertNotRegex(text, r"(?m)^\s*GH_DISPATCH_TOKEN\s*=")   # 機密不可寫進版本控制的檔案


DRIVER_PORTFOLIO = r"""
import { timingSafeEqual } from 'node:crypto';
import { pathToFileURL } from 'node:url';
if (!globalThis.crypto.subtle.timingSafeEqual) {
  globalThis.crypto.subtle.timingSafeEqual = (a, b) => timingSafeEqual(a, b);
}
const mod = await import(pathToFileURL(process.argv[2]).href);
const { validateManualPortfolioPayload, dispatchPortfolioOrder, validatePortfolioPolicyPayload, dispatchPortfolioPolicy } = mod;

const out = {};
out.badBlacklist = validateManualPortfolioPayload({ action: 'BUY', ticker: '00406A', shares: 1000, reason: 'test' });
out.badShares = validateManualPortfolioPayload({ action: 'BUY', ticker: '0050', shares: 1.5, reason: 'test' });
out.badReason = validateManualPortfolioPayload({ action: 'HOLD', reason: '   ' });
out.goodBuy = validateManualPortfolioPayload({
  trade_date: '2026-12-18',
  action: 'BUY',
  orders: [{ action: 'BUY', ticker: '0050', shares: 1000 }],
  reason: '長天期分批買進',
  force: true,
});

// dispatchPortfolioOrder 請求內容與重試
const calls = [];
const mockFetch = async (url, init) => {
  calls.push({ url, init });
  return { status: 204 };
};
const env = {
  ACCESS_PASSCODE: 'pass123',
  COOKIE_SECRET: 'cookie-secret-xyz',
  GH_DISPATCH_TOKEN: 'SECRET-PORT-TOKEN',
  GH_REPO: 'owner/repo',
};
out.dispatchRes = await dispatchPortfolioOrder(env, out.goodBuy.normalized, mockFetch, async () => {});
out.dispatchCall = calls[0] ? { url: calls[0].url, body: JSON.parse(calls[0].init.body) } : null;

// fetch() 路由驗證：未登入回 401，登入後 /api/capabilities 回 200，/api/paper_portfolio/decision 攔截與 202
const unauthCaps = await mod.default.fetch(new Request('https://example.com/api/capabilities'), env);
out.unauthCapsStatus = unauthCaps.status;
const unauthPost = await mod.default.fetch(new Request('https://example.com/api/paper_portfolio/decision', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ action: 'HOLD', reason: 'test' }),
}), env);
out.unauthPostStatus = unauthPost.status;

const loginRes = await mod.default.fetch(new Request('https://example.com/__auth', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ passcode: 'pass123' }),
}), env);
const setCookie = loginRes.headers.get('Set-Cookie') || '';
const cookiePair = setCookie.split(';')[0];

const capsRes = await mod.default.fetch(new Request('https://example.com/api/capabilities', {
  headers: { Cookie: cookiePair },
}), env);
out.capsStatus = capsRes.status;
out.capsBody = await capsRes.json();

const blkRes = await mod.default.fetch(new Request('https://example.com/api/paper_portfolio/decision', {
  method: 'POST',
  headers: { Cookie: cookiePair, 'Content-Type': 'application/json' },
  body: JSON.stringify({ action: 'BUY', ticker: '00406A', shares: 1000, reason: '黑名單' }),
}), env);
out.blkStatus = blkRes.status;
out.blkBody = await blkRes.json();

const origFetch = globalThis.fetch;
globalThis.fetch = mockFetch;
try {
  const okRes = await mod.default.fetch(new Request('https://example.com/api/paper_portfolio/decision', {
    method: 'POST',
    headers: { Cookie: cookiePair, 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'HOLD', reason: '長天期續抱' }),
  }), env);
  out.okStatus = okRes.status;
  out.okBody = await okRes.json();

  // /api/paper_portfolio/policy 測試：未登入 401、越界 400、合法 202 並傳入 UPDATE_POLICY + policy_json
  const unauthPol = await mod.default.fetch(new Request('https://example.com/api/paper_portfolio/policy', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ band_profile: 'wide' }),
  }), env);
  out.unauthPolStatus = unauthPol.status;

  out.badPolRange = validatePortfolioPolicyPayload({ cooldown_trading_days: 99 });
  out.badPolUnknown = validatePortfolioPolicyPayload({ evil: true });
  out.badPolMix = validatePortfolioPolicyPayload({ high_div_mix: { '00406A': 1.0 } });

  const badPolRes = await mod.default.fetch(new Request('https://example.com/api/paper_portfolio/policy', {
    method: 'POST',
    headers: { Cookie: cookiePair, 'Content-Type': 'application/json' },
    body: JSON.stringify({ min_drift_pct: 99.0 }),
  }), env);
  out.badPolStatus = badPolRes.status;
  out.badPolBody = await badPolRes.json();

  const polCallsBefore = calls.length;
  const okPolRes = await mod.default.fetch(new Request('https://example.com/api/paper_portfolio/policy', {
    method: 'POST',
    headers: { Cookie: cookiePair, 'Content-Type': 'application/json' },
    body: JSON.stringify({
      band_profile: 'wide',
      regime_tilt: 'defensive',
      cooldown_trading_days: 45,
      min_trade_amount_twd: 80000,
      min_drift_pct: 7.5,
      dividend_reinvest_threshold_twd: 2500,
      tsmc_soft_warning_pct: 48.0,
    }),
  }), env);
  out.okPolStatus = okPolRes.status;
  out.okPolBody = await okPolRes.json();
  out.polDispatchCall = calls[polCallsBefore] ? { url: calls[polCallsBefore].url, body: JSON.parse(calls[polCallsBefore].init.body) } : null;
} finally {
  globalThis.fetch = origFetch;
}
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過 Worker 模擬投組測試")
class TestWorkerPortfolioRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="twfin_worker_pp_")
        worker = _render_worker(cls.tmp)
        driver = os.path.join(cls.tmp, "driver_pp.mjs")
        with open(driver, "w", encoding="utf-8") as f:
            f.write(DRIVER_PORTFOLIO)
        r = subprocess.run(["node", driver, worker], capture_output=True, text=True, encoding="utf-8", timeout=60)
        if r.returncode != 0:
            raise AssertionError("node 執行失敗：" + r.stderr)
        cls.o = json.loads(r.stdout.strip().splitlines()[-1])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_payload_validation(self):
        self.assertFalse(self.o["badBlacklist"]["ok"])
        self.assertIn("00406A", self.o["badBlacklist"]["error"])
        self.assertFalse(self.o["badShares"]["ok"])
        self.assertFalse(self.o["badReason"]["ok"])
        self.assertTrue(self.o["goodBuy"]["ok"])
        self.assertEqual(self.o["goodBuy"]["normalized"]["ticker"], "0050")

    def test_dispatch_portfolio_order(self):
        self.assertTrue(self.o["dispatchRes"]["ok"])
        self.assertIn("/workflows/paper_portfolio_manual.yml/dispatches", self.o["dispatchCall"]["url"])
        inputs = self.o["dispatchCall"]["body"]["inputs"]
        self.assertEqual(inputs["action"], "BUY")
        self.assertEqual(inputs["ticker"], "0050")
        self.assertEqual(inputs["shares"], "1000")
        self.assertEqual(inputs["force"], "true")

    def test_auth_capabilities_and_order_routes(self):
        self.assertEqual(self.o["unauthCapsStatus"], 401)
        self.assertEqual(self.o["unauthPostStatus"], 401)
        self.assertEqual(self.o["capsStatus"], 200)
        self.assertTrue(self.o["capsBody"]["paper_portfolio_write"])
        self.assertEqual(self.o["blkStatus"], 400)
        self.assertIn("00406A", self.o["blkBody"]["message"])
        self.assertEqual(self.o["okStatus"], 202)
        self.assertEqual(self.o["okBody"]["status"], "accepted")

    def test_policy_validation_and_route(self):
        self.assertEqual(self.o["unauthPolStatus"], 401)
        self.assertFalse(self.o["badPolRange"]["ok"])
        self.assertFalse(self.o["badPolUnknown"]["ok"])
        self.assertFalse(self.o["badPolMix"]["ok"])
        self.assertEqual(self.o["badPolStatus"], 400)
        self.assertIn("min_drift_pct", self.o["badPolBody"]["message"])
        self.assertEqual(self.o["okPolStatus"], 202)
        self.assertEqual(self.o["okPolBody"]["status"], "accepted")
        pcall = self.o["polDispatchCall"]
        self.assertIn("/workflows/paper_portfolio_manual.yml/dispatches", pcall["url"])
        inputs = pcall["body"]["inputs"]
        self.assertEqual(inputs["action"], "UPDATE_POLICY")
        pol_json = json.loads(inputs["policy_json"])
        self.assertEqual(pol_json["band_profile"], "wide")
        self.assertEqual(pol_json["cooldown_trading_days"], 45)


@unittest.skipUnless(shutil.which("node"), "node 未安裝，略過 Worker 拆分與 PWA 測試")
class TestWorkerSplitDataAndPwaRoutes(unittest.TestCase):
    def test_split_data_json_etag_and_pwa_assets(self):
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("build_worker_split", os.path.join(ROOT, "cloudflare", "build_worker.py"))
        bw = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bw)

        tmp = Path(tempfile.mkdtemp(prefix="twfin_worker_split_"))
        try:
            bw.DOCS_HTML = tmp / "index.html"
            bw.DOCS_DATA = tmp / "data.json"
            bw.DOCS_MANIFEST = tmp / "manifest.webmanifest"
            bw.DOCS_ICON = tmp / "icon.svg"
            bw.DOCS_HTML.write_text("<html><!-- twfin-snapshot-slot --><script>app()</script></html>", encoding="utf-8")
            bw.DOCS_DATA.write_text('{"generated_at": "2026-12-18", "ok": true}', encoding="utf-8")
            bw.DOCS_MANIFEST.write_text('{"name":"TWFin"}', encoding="utf-8")
            bw.DOCS_ICON.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")

            src = bw.render_worker_source()
            worker = tmp / "worker.mjs"
            worker.write_text(src, encoding="utf-8")
            driver = tmp / "driver.mjs"
            driver.write_text(r"""
import { timingSafeEqual } from 'node:crypto';
import { pathToFileURL } from 'node:url';
if (!globalThis.crypto.subtle.timingSafeEqual) {
  globalThis.crypto.subtle.timingSafeEqual = (a, b) => timingSafeEqual(a, b);
}
const mod = await import(pathToFileURL(process.argv[2]).href);
const env = { ACCESS_PASSCODE: 'p1', COOKIE_SECRET: 'c1' };

const man = await mod.default.fetch(new Request('https://example.com/manifest.webmanifest'), env);
const ico = await mod.default.fetch(new Request('https://example.com/icon.svg'), env);
const unauth = await mod.default.fetch(new Request('https://example.com/data.json'), env);

const loginRes = await mod.default.fetch(new Request('https://example.com/__auth', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ passcode: 'p1' }),
}), env);
const cookiePair = (loginRes.headers.get('Set-Cookie') || '').split(';')[0];

const htmlRes = await mod.default.fetch(new Request('https://example.com/', { headers: { Cookie: cookiePair } }), env);
const htmlText = await htmlRes.text();
const dataRes = await mod.default.fetch(new Request('https://example.com/data.json', { headers: { Cookie: cookiePair } }), env);
const etag = dataRes.headers.get('ETag');
const dataJson = await dataRes.json();
const notMod = await mod.default.fetch(new Request('https://example.com/data.json', {
  headers: { Cookie: cookiePair, 'If-None-Match': etag },
}), env);

console.log(JSON.stringify({
  manStatus: man.status,
  manText: await man.text(),
  icoStatus: ico.status,
  unauthStatus: unauth.status,
  htmlHasSlot: htmlText.includes('twfin-snapshot-slot'),
  dataStatus: dataRes.status,
  etag,
  dataJson,
  notModStatus: notMod.status,
}));
""", encoding="utf-8")
            r = subprocess.run(["node", str(driver), str(worker)], capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout.strip().splitlines()[-1])
            self.assertEqual(out["manStatus"], 200)
            self.assertIn("TWFin", out["manText"])
            self.assertEqual(out["icoStatus"], 200)
            self.assertEqual(out["unauthStatus"], 401)
            self.assertTrue(out["htmlHasSlot"])
            self.assertEqual(out["dataStatus"], 200)
            self.assertTrue(out["etag"])
            self.assertTrue(out["dataJson"]["ok"])
            self.assertEqual(out["notModStatus"], 304)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_decode_cache_avoids_repeated_work_and_avoids_double_gzip(self):
        """Worker 必須快取解碼與解壓後的 plain bytes，不可未設 encodeBody: manual 就手動回傳 Content-Encoding: gzip。"""
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("build_worker_cache", os.path.join(ROOT, "cloudflare", "build_worker.py"))
        bw = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bw)

        tmp = Path(tempfile.mkdtemp(prefix="twfin_worker_cache_"))
        try:
            bw.DOCS_HTML = tmp / "index.html"
            bw.DOCS_DATA = tmp / "data.json"
            bw.DOCS_MANIFEST = tmp / "manifest.webmanifest"
            bw.DOCS_ICON = tmp / "icon.svg"
            bw.DOCS_HTML.write_text("<html><!-- twfin-snapshot-slot --><script>app()</script></html>", encoding="utf-8")
            bw.DOCS_DATA.write_text('{"generated_at":"2026-12-20","cached":true}\n', encoding="utf-8")
            bw.DOCS_MANIFEST.write_text('{"name":"TWFin"}', encoding="utf-8")
            bw.DOCS_ICON.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")

            worker_src = bw.render_worker_source()
            # 防止未來回歸：若設定 Content-Encoding 卻未搭配 encodeBody，Cloudflare Workers 會二次壓縮導致 ERR_CONTENT_DECODING_FAILED
            if "Content-Encoding" in worker_src:
                self.assertIn("encodeBody", worker_src)
            self.assertNotIn('headers["Content-Encoding"] = "gzip"', worker_src)

            worker = tmp / "worker.mjs"
            worker.write_text(worker_src, encoding="utf-8")
            driver = tmp / "driver_cache.mjs"
            driver.write_text(r"""
import { timingSafeEqual } from 'node:crypto';
import { pathToFileURL } from 'node:url';
if (!globalThis.crypto.subtle.timingSafeEqual) {
  globalThis.crypto.subtle.timingSafeEqual = (a, b) => timingSafeEqual(a, b);
}

let atobCalls = 0;
let gunzipCalls = 0;
const origAtob = globalThis.atob;
globalThis.atob = (s) => {
  atobCalls += 1;
  return origAtob(s);
};
const OrigDS = globalThis.DecompressionStream;
globalThis.DecompressionStream = class CountingDS extends OrigDS {
  constructor(fmt) {
    gunzipCalls += 1;
    super(fmt);
  }
};

const mod = await import(pathToFileURL(process.argv[2]).href);
const env = { ACCESS_PASSCODE: 'p1', COOKIE_SECRET: 'c1' };

// PWA 靜態檔重複請求：atob 只應各跑 1 次
await mod.default.fetch(new Request('https://example.com/manifest.webmanifest'), env);
await mod.default.fetch(new Request('https://example.com/manifest.webmanifest'), env);
await mod.default.fetch(new Request('https://example.com/icon.svg'), env);
await mod.default.fetch(new Request('https://example.com/icon.svg'), env);
const afterPwaAtob = atobCalls;

const loginRes = await mod.default.fetch(new Request('https://example.com/__auth', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ passcode: 'p1' }),
}), env);
const cookiePair = (loginRes.headers.get('Set-Cookie') || '').split(';')[0];

// 帶與不帶 Accept-Encoding: gzip, br 都應安全回傳 plain bytes（不設 Content-Encoding），避免 Cloudflare 邊緣二次壓縮
const gzHtml1 = await mod.default.fetch(new Request('https://example.com/', {
  headers: { Cookie: cookiePair, 'Accept-Encoding': 'gzip, br' },
}), env);
const gzHtml2 = await mod.default.fetch(new Request('https://example.com/', {
  headers: { Cookie: cookiePair, 'Accept-Encoding': 'gzip, br' },
}), env);
const plainHtml1 = await mod.default.fetch(new Request('https://example.com/', {
  headers: { Cookie: cookiePair },
}), env);
const plainHtml2 = await mod.default.fetch(new Request('https://example.com/', {
  headers: { Cookie: cookiePair },
}), env);

const gzData1 = await mod.default.fetch(new Request('https://example.com/data.json', {
  headers: { Cookie: cookiePair, 'Accept-Encoding': 'gzip, br' },
}), env);
const gzData2 = await mod.default.fetch(new Request('https://example.com/data.json', {
  headers: { Cookie: cookiePair, 'Accept-Encoding': 'gzip, br' },
}), env);
const plainData1 = await mod.default.fetch(new Request('https://example.com/data.json', {
  headers: { Cookie: cookiePair },
}), env);
const plainData2 = await mod.default.fetch(new Request('https://example.com/data.json', {
  headers: { Cookie: cookiePair },
}), env);

const htmlText1 = await gzHtml1.text();
const htmlText2 = await gzHtml2.text();
const htmlText3 = await plainHtml1.text();
const htmlText4 = await plainHtml2.text();
const dataObj1 = await gzData1.json();
const dataObj2 = await gzData2.json();
const dataObj3 = await plainData1.json();
const dataObj4 = await plainData2.json();

console.log(JSON.stringify({
  afterPwaAtob,
  atobFinal: atobCalls,
  gunzipFinal: gunzipCalls,
  gzHtmlEnc: gzHtml1.headers.get('Content-Encoding'),
  gzHtml2Enc: gzHtml2.headers.get('Content-Encoding'),
  plainHtmlEnc: plainHtml1.headers.get('Content-Encoding'),
  gzDataEnc: gzData1.headers.get('Content-Encoding'),
  plainDataEnc: plainData1.headers.get('Content-Encoding'),
  htmlHasSlot: htmlText1.includes('twfin-snapshot-slot'),
  htmlAllSame: htmlText1 === htmlText2 && htmlText2 === htmlText3 && htmlText3 === htmlText4,
  dataCached: dataObj1.cached === true,
  dataAllSame: JSON.stringify(dataObj1) === JSON.stringify(dataObj2) && JSON.stringify(dataObj2) === JSON.stringify(dataObj3) && JSON.stringify(dataObj3) === JSON.stringify(dataObj4),
}));
""", encoding="utf-8")
            r = subprocess.run(["node", str(driver), str(worker)], capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout.strip().splitlines()[-1])
            self.assertEqual(out["afterPwaAtob"], 2)          # manifest + icon 各解碼 1 次
            self.assertEqual(out["atobFinal"], 4)             # manifest + icon + html + data 各僅解碼 1 次
            self.assertEqual(out["gunzipFinal"], 2)           # html + data 各僅解壓 1 次並快取
            self.assertIsNone(out["gzHtmlEnc"])               # 交由 Cloudflare Edge 自動協商壓縮，不雙重 gzip
            self.assertIsNone(out["gzHtml2Enc"])
            self.assertIsNone(out["plainHtmlEnc"])
            self.assertIsNone(out["gzDataEnc"])
            self.assertIsNone(out["plainDataEnc"])
            self.assertTrue(out["htmlHasSlot"])
            self.assertTrue(out["htmlAllSame"])
            self.assertTrue(out["dataCached"])
            self.assertTrue(out["dataAllSame"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

if __name__ == "__main__":
    unittest.main()
