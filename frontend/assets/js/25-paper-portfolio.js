/* =========================================================================
   長天期台股模擬投資組合經理 (Paper Portfolio Manager) — 獨立主分頁 + 互動記帳表單
   資料來源：STATE.paper_portfolio (由 backend/paper_portfolio.py 讀取 portfolio_state.json 與 trade_log.csv)
   ========================================================================= */

let CLOUD_PORTFOLIO_WRITE = false;
let CLOUD_CAP_PROBED = false;

function reloadPaperPortfolioPage() {
  window.location.reload();
}

async function probeCloudPortfolioCapability() {
  if (CLOUD_CAP_PROBED) return;
  if (typeof API_MODE === 'undefined' || API_MODE !== 'snapshot') return;
  if (typeof location !== 'undefined' && location.protocol === 'file:') return;
  CLOUD_CAP_PROBED = true;
  try {
    const res = await fetch('/api/capabilities', { cache: 'no-store' });
    if (!res.ok) return;
    const ct = res.headers.get('content-type') || '';
    if (!ct.includes('json')) return;
    const data = await res.json();
    if (data && data.paper_portfolio_write === true) {
      CLOUD_PORTFOLIO_WRITE = true;
      renderPaperPortfolio();
    }
  } catch (e) {}
}

function ppFmtTwd(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return 'N/A';
  return 'NT$ ' + Math.round(Number(val)).toLocaleString('zh-TW');
}

function ppFmtPct(val, signed = true) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return 'N/A';
  const n = Number(val);
  const cls = n > 0 ? 'pos' : n < 0 ? 'neg' : '';
  const sign = signed && n > 0 ? '+' : '';
  return `<span class="${cls}">${sign}${n.toFixed(2)}%</span>`;
}

function ppActionBadge(action) {
  const act = String(action || 'HOLD').toUpperCase();
  const map = {
    BUY: ['#065f46', '#34d399', 'BUY 買進'],
    SELL: ['#7f1d1d', '#fda4af', 'SELL 賣出'],
    REBALANCE: ['#1e3a8a', '#93c5fd', 'REBALANCE 再平衡'],
    HOLD: ['#1e293b', '#cbd5e1', 'HOLD 續抱'],
  };
  const cfg = map[act] || map.HOLD;
  return `<span class="badge" style="background:${cfg[0]}; color:${cfg[1]}; border:1px solid ${cfg[1]}44;">${esc(cfg[2])}</span>`;
}

function ppTickerCatalog() {
  const out = {};
  (STATE && STATE.etf_center && STATE.etf_center.etfs ? STATE.etf_center.etfs : []).forEach(e => {
    if (e.listing_market === 'TW') {
      const livePx = e.live && e.live.last_close ? e.live.last_close : e.close_price;
      out[e.etf_code] = { ticker: e.etf_code, name: e.etf_name, price: livePx ? Number(livePx) : null };
    }
  });
  const st = STATE && STATE.paper_portfolio && STATE.paper_portfolio.state;
  if (st && st.holdings) {
    Object.values(st.holdings).forEach(h => {
      out[h.ticker] = { ticker: h.ticker, name: h.name || h.ticker, price: h.last_price ? Number(h.last_price) : null };
    });
  }
  return out;
}

function paperPortfolioLineChart(curve) {
  if (!curve || !Array.isArray(curve.dates) || curve.dates.length < 2) {
    const cnt = (curve && Array.isArray(curve.dates)) ? curve.dates.length : 0;
    return `<div style="padding:16px; border-radius:10px; background:#090e1a; border:1px dashed #334155; color:#94a3b8; font-size:14px;">
      📈 目前已記錄 <strong>${cnt}</strong> 個交易日決策，累積滿 2 個不同交易日後將自動繪製「模擬投資組合 vs 同期買進持有 0050（含息）」淨值對照曲線。
    </div>`;
  }
  const W = 900, H = 240, PL = 58, PR = 16, PT = 14, PB = 28;
  const pArr = curve.portfolio_ret_pct || [];
  const bArr = curve.benchmark_ret_pct || [];
  const all = [...pArr, ...bArr].filter(v => Number.isFinite(v));
  let lo = Math.min(0, ...all), hi = Math.max(0, ...all);
  if (hi - lo < 1) { lo -= 1; hi += 1; }
  const pad = (hi - lo) * 0.1; lo -= pad; hi += pad;
  const n = curve.dates.length;
  const x = i => PL + (n === 1 ? 0 : i * (W - PL - PR) / (n - 1));
  const y = v => PT + (hi - v) * (H - PT - PB) / (hi - lo);

  const grid = [0, 1, 2, 3, 4].map(t => {
    const v = lo + (hi - lo) * t / 4;
    return `<line x1="${PL}" x2="${W - PR}" y1="${y(v)}" y2="${y(v)}" stroke="rgba(255,255,255,.08)"/>
            <text x="${PL - 6}" y="${y(v) + 4}" font-size="11" fill="#9aabc6" text-anchor="end">${v >= 0 ? '+' : ''}${v.toFixed(1)}%</text>`;
  }).join('');

  const zeroLine = (lo < 0 && hi > 0)
    ? `<line x1="${PL}" x2="${W - PR}" y1="${y(0)}" y2="${y(0)}" stroke="rgba(148,163,184,.35)" stroke-dasharray="3 3"/>`
    : '';

  const poly = (arr, color, dash) => {
    const pts = arr.map((v, i) => Number.isFinite(v) ? `${x(i).toFixed(1)},${y(v).toFixed(1)}` : null).filter(Boolean).join(' ');
    return `<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="${dash ? 1.8 : 2.5}" ${dash ? 'stroke-dasharray="5 4"' : ''}/>`;
  };

  const first = curve.dates[0], last = curve.dates[n - 1];
  return `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="模擬投組與 0050 含息基準累積報酬對照" style="max-width:900px;">
    ${grid}${zeroLine}
    ${poly(bArr, '#94a3b8', true)}
    ${poly(pArr, '#10b981', false)}
    <text x="${PL}" y="${H - 6}" font-size="11" fill="#9aabc6">${esc(first)}</text>
    <text x="${W - PR}" y="${H - 6}" font-size="11" fill="#9aabc6" text-anchor="end">${esc(last)}</text>
  </svg>`;
}

function loadPaperPortfolioIntoAnalyzer() {
  const pp = STATE && STATE.paper_portfolio;
  const st = pp && pp.state;
  const holdings = st && st.holdings ? Object.values(st.holdings) : [];
  if (!holdings.length) {
    alert('目前模擬投組為「空手（100% 現金）」，尚無 ETF 持股可帶入穿透診斷器。');
    return;
  }
  const etfSet = new Set(((STATE.etf_center && STATE.etf_center.etfs) || []).map(e => e.etf_code));
  const next = [];
  holdings.forEach(h => {
    if (etfSet.has(h.ticker) && (h.market_value_twd || 0) > 0) {
      next.push({ etf_code: h.ticker, amount: Math.max(0.1, Math.round((h.market_value_twd / 10000) * 10) / 10) });
    }
  });
  if (!next.length) {
    alert('目前模擬持股（如純個股部位）不在 ETF 清單內，無法帶入 ETF 穿透診斷器。');
    return;
  }
  USER_PORTFOLIO = next;
  if (typeof setAppMode === 'function') setAppMode('ETF');
  if (typeof renderUserPortfolioAnalysis === 'function') renderUserPortfolioAnalysis();
  if (typeof scrollToSectionId === 'function') scrollToSectionId('userPortfolioAnalysisOutput');
}

function onPpActionChange() {
  const actEl = document.getElementById('ppFormAction');
  const fieldsEl = document.getElementById('ppOrderInputsRow');
  if (!actEl || !fieldsEl) return;
  const isHold = actEl.value === 'HOLD';
  fieldsEl.style.opacity = isHold ? '0.45' : '1';
  ['ppFormTickerSelect', 'ppFormTickerCustom', 'ppFormShares', 'ppFormPrice'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = isHold;
  });
  updatePpOrderPreview();
}

function updatePpOrderPreview() {
  const preview = document.getElementById('ppOrderPreviewBox');
  if (!preview) return;
  const act = (document.getElementById('ppFormAction') || {}).value || 'HOLD';
  if (act === 'HOLD') {
    preview.textContent = '預設動作 HOLD：不執行買賣，僅依最新收盤價結算總資產並寫入今日續抱紀錄。';
    return;
  }
  const customCode = ((document.getElementById('ppFormTickerCustom') || {}).value || '').trim().toUpperCase();
  const selCode = ((document.getElementById('ppFormTickerSelect') || {}).value || '').trim().toUpperCase();
  const ticker = customCode || selCode;
  const shares = parseInt((document.getElementById('ppFormShares') || {}).value || '0', 10);
  const priceInput = parseFloat((document.getElementById('ppFormPrice') || {}).value || '');
  const cat = ppTickerCatalog();
  const px = Number.isFinite(priceInput) && priceInput > 0 ? priceInput : ((cat[ticker] && cat[ticker].price) || 0);
  if (!ticker || !Number.isFinite(shares) || shares <= 0 || px <= 0) {
    preview.textContent = '請選擇或輸入標的代號與正整數股數，系統將即時估算成交金額、6 折手續費與證交稅。';
    return;
  }
  const gross = Math.round(shares * px * 100) / 100;
  const fee = Math.max(1, Math.round(gross * 0.001425 * 0.6));
  const taxRate = ticker.startsWith('00') ? 0.001 : 0.003;
  const tax = act === 'SELL' ? Math.floor(gross * taxRate) : 0;
  const net = act === 'BUY' ? -(gross + fee) : (gross - fee - tax);
  preview.innerHTML = `預估 <strong>${esc(act)} ${esc(ticker)}</strong> ${shares.toLocaleString('zh-TW')} 股 @ ${px.toFixed(2)} ＝ 成交金額 ${ppFmtTwd(gross)}｜手續費 ${ppFmtTwd(fee)}｜證交稅 ${ppFmtTwd(tax)}｜淨現金變動 <strong>${net >= 0 ? '+' : '-'}${ppFmtTwd(Math.abs(net))}</strong>`;
}

async function submitPaperPortfolioOrder() {
  const statusEl = document.getElementById('ppFormStatus');
  const btn = document.getElementById('ppFormSubmitBtn');
  const setMsg = (ok, msg) => {
    if (!statusEl) return;
    statusEl.style.display = 'block';
    statusEl.style.background = ok ? 'rgba(16,185,129,0.14)' : 'rgba(244,63,94,0.14)';
    statusEl.style.border = ok ? '1px solid rgba(52,211,153,0.45)' : '1px solid rgba(251,113,133,0.45)';
    statusEl.style.color = ok ? '#6ee7b7' : '#fda4af';
    statusEl.textContent = msg;
  };

  const tradeDate = ((document.getElementById('ppFormDate') || {}).value || '').trim();
  const act = ((document.getElementById('ppFormAction') || {}).value || 'HOLD').toUpperCase();
  const customCode = ((document.getElementById('ppFormTickerCustom') || {}).value || '').trim().toUpperCase();
  const selCode = ((document.getElementById('ppFormTickerSelect') || {}).value || '').trim().toUpperCase();
  const ticker = customCode || selCode;
  const shares = parseInt((document.getElementById('ppFormShares') || {}).value || '0', 10);
  const priceRaw = ((document.getElementById('ppFormPrice') || {}).value || '').trim();
  const reason = ((document.getElementById('ppFormReason') || {}).value || '').trim();
  const force = !!((document.getElementById('ppFormForce') || {}).checked);

  if (!reason) {
    setMsg(false, '請輸入 100 字以內的決策理由。');
    return;
  }

  const orders = [];
  if (act === 'BUY' || act === 'SELL') {
    if (!ticker) {
      setMsg(false, '請選擇或輸入標的代號。');
      return;
    }
    if (!Number.isFinite(shares) || shares <= 0) {
      setMsg(false, '股數必須為正整數。');
      return;
    }
    const od = { action: act, ticker, shares };
    if (priceRaw) {
      const px = parseFloat(priceRaw);
      if (!Number.isFinite(px) || px <= 0) {
        setMsg(false, '成交價必須大於 0，或留空自動套用官方收盤價。');
        return;
      }
      od.price = px;
    }
    orders.push(od);
  }

  if (btn) btn.disabled = true;
  try {
    const res = await apiPost('/api/paper_portfolio/decision', {
      trade_date: tradeDate || undefined,
      action: act,
      orders,
      reason,
      force,
    });
    const data = await res.json();
    if (res.status === 202 || data.status === 'accepted') {
      if (statusEl) {
        statusEl.style.display = 'block';
        statusEl.style.background = 'rgba(16,185,129,0.14)';
        statusEl.style.border = '1px solid rgba(52,211,153,0.45)';
        statusEl.style.color = '#6ee7b7';
        statusEl.innerHTML = `${esc(data.message || '已送出至 GitHub Actions 記帳排程！')} `
          + `<button type="button" class="btn btn-outline btn-sm" style="margin-left:8px;" onclick="reloadPaperPortfolioPage()">🔄 重新整理頁面</button>`;
      }
      return;
    }
    if (!res.ok || data.status !== 'ok') {
      setMsg(false, '❌ 寫入失敗：' + (data.message || ('HTTP ' + res.status)));
      return;
    }
    STATE = data.dashboard;
    renderAll();
    if (typeof setAppMode === 'function') setAppMode('PORT');
    const stBox = document.getElementById('ppFormStatus');
    if (stBox) {
      stBox.style.display = 'block';
      stBox.style.background = 'rgba(16,185,129,0.14)';
      stBox.style.border = '1px solid rgba(52,211,153,0.45)';
      stBox.style.color = '#6ee7b7';
      stBox.textContent = `✅ 已更新模擬帳本：${data.decision.date} ${data.decision.action}（寫入 ${data.decision.rows_written} 筆操作日誌）`;
    }
  } catch (err) {
    setMsg(false, '❌ 無法連線至伺服器：' + (err && err.message ? err.message : err));
  } finally {
    const b = document.getElementById('ppFormSubmitBtn');
    const canWriteNow = (typeof API_MODE !== 'undefined' && API_MODE === 'live') || CLOUD_PORTFOLIO_WRITE;
    if (b) b.disabled = !canWriteNow;
  }
}

function renderPaperPortfolio() {
  const box = document.getElementById('paperPortfolioContainer');
  if (!box) return;
  probeCloudPortfolioCapability();
  const pp = STATE && STATE.paper_portfolio;
  if (!pp || !pp.state) {
    box.innerHTML = '<div class="etf-clean-card">目前尚無模擬投資組合資料，請先執行初始化或盤後排程。</div>';
    return;
  }
  const st = pp.state;
  const tot = st.totals || {};
  const bench = st.benchmark_0050 || {};
  const holdings = Object.values(st.holdings || {});
  const logs = Array.isArray(pp.logs) ? pp.logs : [];
  const cap = Number(st.initial_capital_twd || 1000000);
  const nav = Number(tot.total_nav_twd || cap);
  const cash = Number(st.cash_twd || 0);
  const cashPct = nav > 0 ? (cash / nav) * 100 : 100;
  const bNav = Number(bench.nav_twd || cap);
  const isLiveApi = (typeof API_MODE !== 'undefined' && API_MODE === 'live');
  const canWrite = isLiveApi || CLOUD_PORTFOLIO_WRITE;
  const modeBadgeHtml = isLiveApi
    ? '<span class="badge badge-grade-A">本機 API 已連線・即時寫入</span>'
    : (CLOUD_PORTFOLIO_WRITE
      ? '<span class="badge badge-grade-A">☁️ Cloudflare 雲端記帳已啟用（背景寫回並重部署）</span>'
      : '<span class="badge badge-grade-C">雲端純靜態模式・唯讀檢視</span>');
  const modeCalloutHtml = isLiveApi
    ? ''
    : (CLOUD_PORTFOLIO_WRITE
      ? `<div class="callout" style="margin-bottom:12px; --callout-col:#10b981; font-size:13.5px;">
          ☁️ 已連線 Cloudflare Worker 雲端記帳：送出後會透過 GitHub Actions 執行硬性風控與寫入帳本，約 40～90 秒自動重新部署 Cloudflare 網頁（重整後即可看到新紀錄）。
        </div>`
      : `<div class="callout" style="margin-bottom:12px; --callout-col:#38bdf8; font-size:13.5px;">
          ℹ️ 目前為雲端唯讀檢視模式：帳本由每日盤後排程自動更新；若要在網頁手動下單記帳，請於本機啟動 <code>python backend/server.py</code> 或於 Cloudflare Worker 設定 <code>GH_DISPATCH_TOKEN</code>。
        </div>`);
  const catalog = ppTickerCatalog();
  const coreList = (st.policy && st.policy.core_universe) || ['0050', '006208', '0052', '2330', '0056', '00878', '00919', '00713', '00891'];
  const tickerOptions = coreList.map(code => {
    const info = catalog[code] || { ticker: code, name: code === '2330' ? '台積電' : code, price: null };
    const pxTxt = info.price ? ` (${info.price})` : '';
    return `<option value="${esc(code)}">${esc(code)} ${esc(info.name)}${esc(pxTxt)}</option>`;
  }).join('');

  const holdingsRows = holdings.length
    ? holdings.map(h => `
      <tr>
        <td><strong>${esc(h.ticker)}</strong></td>
        <td>${esc(h.name || h.ticker)}</td>
        <td><span class="badge badge-grade-B">${esc(h.asset_type || 'ETF')}</span></td>
        <td style="text-align:right;">${Number(h.shares || 0).toLocaleString('zh-TW')}</td>
        <td style="text-align:right;">${Number(h.avg_cost || 0).toFixed(2)}</td>
        <td style="text-align:right;">${Number(h.last_price || 0).toFixed(2)}</td>
        <td style="text-align:right;">${ppFmtTwd(h.market_value_twd)}</td>
        <td style="text-align:right;">${Number(h.weight_pct || 0).toFixed(1)}%</td>
        <td style="text-align:right;">${ppFmtTwd(h.unrealized_pnl_twd)} (${ppFmtPct(h.unrealized_pnl_pct)})</td>
      </tr>`).join('')
    : `<tr><td colspan="9" style="text-align:center; color:#94a3b8; padding:16px;">目前空手觀望（現金 100%｜可用資金 ${ppFmtTwd(cash)}）</td></tr>`;

  const logRows = logs.length
    ? logs.slice(0, 30).map(r => `
      <tr>
        <td style="white-space:nowrap;">${esc(r.date)}</td>
        <td>${ppActionBadge(r.action)}</td>
        <td><strong>${esc(r.ticker)}</strong> ${r.name && r.name !== '-' ? esc(r.name) : ''}</td>
        <td style="text-align:right;">${Number(r.shares || 0) > 0 ? Number(r.shares).toLocaleString('zh-TW') : '—'}</td>
        <td style="text-align:right;">${Number(r.price || 0) > 0 ? Number(r.price).toFixed(2) : '—'}</td>
        <td style="text-align:right;">${Number(r.fee || 0) + Number(r.tax || 0) > 0 ? ppFmtTwd(Number(r.fee || 0) + Number(r.tax || 0)) : '—'}</td>
        <td style="text-align:right;">${ppFmtTwd(r.total_nav)} (${ppFmtPct(r.cum_return_pct)})</td>
        <td style="text-align:right;">${ppFmtTwd(r.benchmark_0050_nav)} (${ppFmtPct(r.benchmark_0050_return_pct)})</td>
        <td style="min-width:220px; font-size:13px; color:#cbd5e1;">${esc(r.reason)}</td>
      </tr>`).join('')
    : `<tr><td colspan="9" style="text-align:center; color:#94a3b8; padding:16px;">尚未有每日操作紀錄，待首次盤後決策執行後自動寫入 trade_log.csv。</td></tr>`;

  const policy = st.policy || {};
  const excludedTxt = (policy.excluded_tickers || []).join('、') || '00406A、00400A、00631L';
  const coreTxt = coreList.join('、');
  const briefingContent = st.last_briefing_md
    ? `<pre style="margin-top:10px; white-space:pre-wrap; background:#090e1a; padding:14px 16px; border-radius:10px; border:1px solid #334155; font-family:inherit; font-size:14.5px; line-height:1.75; color:#e2e8f0;">${esc(st.last_briefing_md)}</pre>`
    : `<div style="margin-top:10px; padding:12px; border-radius:8px; background:#090e1a; color:#94a3b8;">尚未記錄盤後簡報，待第一次決策寫入後自動顯示於此。</div>`;

  box.innerHTML = `
    <div class="etf-section-banner" style="border-left-color:#10b981; margin-bottom:18px;">
      <div>
        <div class="etf-section-title" style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <span>💼 長天期台股模擬投資組合經理</span>
          ${ppActionBadge(st.last_action || 'HOLD')}
        </div>
        <div class="etf-section-sub">
          帳本來源：<code>portfolio_state.json</code> ＋ <code>trade_log.csv</code>｜估值基準日：${esc(tot.as_of_date || '初始化中')}｜手續費 0.1425% × 6 折（低消 1 元）、證交稅 ETF 0.1% / 個股 0.3%
        </div>
      </div>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <button class="btn btn-outline" onclick="loadPaperPortfolioIntoAnalyzer()">🔍 帶入 ETF 穿透診斷器</button>
      </div>
    </div>

    <div class="etf-grid-4" style="margin-bottom:18px;">
      <div class="etf-clean-card" style="padding:16px;">
        <div style="font-size:13px; color:#94a3b8;">目前總資產淨值（本金 100 萬）</div>
        <div style="font-size:24px; font-weight:800; color:#f8fafc; margin-top:4px;">${ppFmtTwd(nav)}</div>
        <div style="font-size:14px; margin-top:4px;">累積報酬：${ppFmtPct(tot.cum_return_pct)}</div>
      </div>
      <div class="etf-clean-card" style="padding:16px;">
        <div style="font-size:13px; color:#94a3b8;">同期買進並持有 0050（含息）</div>
        <div style="font-size:24px; font-weight:800; color:#cbd5e1; margin-top:4px;">${ppFmtTwd(bNav)}</div>
        <div style="font-size:14px; margin-top:4px;">0050 報酬：${ppFmtPct(bench.return_pct)} ｜ Alpha：${ppFmtPct(tot.alpha_vs_0050_pct)}</div>
      </div>
      <div class="etf-clean-card" style="padding:16px;">
        <div style="font-size:13px; color:#94a3b8;">可用現金（現金比重 ${cashPct.toFixed(1)}%）</div>
        <div style="font-size:24px; font-weight:800; color:#38bdf8; margin-top:4px;">${ppFmtTwd(cash)}</div>
        <div style="font-size:13px; color:#94a3b8; margin-top:4px;">待再投入高股息：${ppFmtTwd(st.pending_high_div_cash_twd || 0)}</div>
      </div>
      <div class="etf-clean-card" style="padding:16px;">
        <div style="font-size:13px; color:#94a3b8;">累積股息與交易成本</div>
        <div style="font-size:24px; font-weight:800; color:#34d399; margin-top:4px;">${ppFmtTwd(tot.total_dividends_twd || 0)}</div>
        <div style="font-size:13px; color:#94a3b8; margin-top:4px;">手續費 ${ppFmtTwd(tot.total_fees_paid_twd || 0)} ｜ 證交稅 ${ppFmtTwd(tot.total_tax_paid_twd || 0)}</div>
      </div>
    </div>

    <div id="ppBriefingCard" class="etf-clean-card" style="margin-bottom:20px; border-left:5px solid #10b981;">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
        <div style="font-size:19px; font-weight:800; color:#f8fafc;">📋 最新盤後模擬簡報與紀律護欄（預設展開）</div>
        <span class="badge badge-grade-A">最近決策日：${esc(st.last_decision_date || '尚未執行')}</span>
      </div>
      <div style="margin-top:8px; font-size:13.5px; color:#cbd5e1; line-height:1.6;">
        <span><strong>核心標的池：</strong>${esc(coreTxt)}</span> ｜
        <span><strong>硬性排除：</strong>${esc(excludedTxt)}（及所有主動型 A 結尾 / Covered Call / 槓桿反向 ETF）</span>
      </div>
      ${briefingContent}
    </div>

    <div id="ppCurveCard" class="etf-clean-card" style="margin-bottom:20px;">
      <div style="font-size:18px; font-weight:800; color:#f8fafc; margin-bottom:8px;">
        📈 累積報酬率走勢對照（模擬投資組合 vs 買進持有 0050 含息再投入）
      </div>
      <div style="font-size:13px; color:#94a3b8; margin-bottom:10px;">
        <span style="margin-right:16px;"><span style="display:inline-block; width:16px; height:3px; background:#10b981; vertical-align:middle; margin-right:4px;"></span>模擬投資組合</span>
        <span><span style="display:inline-block; width:16px; height:3px; background:#94a3b8; border-top:1px dashed #94a3b8; vertical-align:middle; margin-right:4px;"></span>買進持有 0050（含息再投入）</span>
      </div>
      ${paperPortfolioLineChart(pp.curve)}
    </div>

    <div id="ppHoldingsCard" class="etf-clean-card" style="margin-bottom:20px;">
      <div style="font-size:18px; font-weight:800; color:#f8fafc; margin-bottom:10px;">💼 目前持股明細</div>
      <div style="overflow-x:auto;">
        <table style="font-size:14px;">
          <thead>
            <tr><th>代號</th><th>名稱</th><th>類別</th><th style="text-align:right;">股數</th><th style="text-align:right;">平均成本</th><th style="text-align:right;">最新收盤</th><th style="text-align:right;">市值</th><th style="text-align:right;">權重</th><th style="text-align:right;">未實現損益</th></tr>
          </thead>
          <tbody>${holdingsRows}</tbody>
        </table>
      </div>
    </div>

    <div id="ppOrderCard" class="etf-clean-card" style="margin-bottom:20px; border-left:5px solid #38bdf8;">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
        <div>
          <div style="font-size:18px; font-weight:800; color:#f8fafc;">✍️ 網頁手動記帳（BUY / SELL / HOLD）</div>
          <div style="font-size:13.5px; color:#94a3b8;">寫入前皆會經過後端硬性風控護欄檢查（排除 00406A 等黑名單、不可買超現金、不可賣超庫存）。</div>
        </div>
        ${modeBadgeHtml}
      </div>
      ${modeCalloutHtml}
      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(170px, 1fr)); gap:10px; margin-bottom:10px;">
        <label style="font-size:13.5px; color:#cbd5e1;">交易日期
          <input id="ppFormDate" type="date" value="${esc(tot.as_of_date || '')}" style="width:100%; margin-top:4px; padding:7px 10px;" ${canWrite ? '' : 'disabled'} />
        </label>
        <label style="font-size:13.5px; color:#cbd5e1;">操作動作
          <select id="ppFormAction" onchange="onPpActionChange()" style="width:100%; margin-top:4px; padding:7px 10px;" ${canWrite ? '' : 'disabled'}>
            <option value="HOLD">HOLD（續抱觀望）</option>
            <option value="BUY">BUY（買進）</option>
            <option value="SELL">SELL（賣出）</option>
          </select>
        </label>
      </div>
      <div id="ppOrderInputsRow" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:10px; margin-bottom:10px; opacity:0.45;">
        <label style="font-size:13.5px; color:#cbd5e1;">核心標的清單
          <select id="ppFormTickerSelect" onchange="updatePpOrderPreview()" style="width:100%; margin-top:4px; padding:7px 10px;" disabled>
            ${tickerOptions}
          </select>
        </label>
        <label style="font-size:13.5px; color:#cbd5e1;">或自訂代號（覆寫選單）
          <input id="ppFormTickerCustom" type="text" placeholder="例如 2330 或 006208" oninput="updatePpOrderPreview()" style="width:100%; margin-top:4px; padding:7px 10px;" disabled />
        </label>
        <label style="font-size:13.5px; color:#cbd5e1;">股數（正整數）
          <input id="ppFormShares" type="number" min="1" step="1" value="1000" oninput="updatePpOrderPreview()" style="width:100%; margin-top:4px; padding:7px 10px;" disabled />
        </label>
        <label style="font-size:13.5px; color:#cbd5e1;">成交價（留空取官方收盤）
          <input id="ppFormPrice" type="number" min="0.01" step="0.01" placeholder="自動帶入官方價" oninput="updatePpOrderPreview()" style="width:100%; margin-top:4px; padding:7px 10px;" disabled />
        </label>
      </div>
      <div style="margin-bottom:10px;">
        <label style="font-size:13.5px; color:#cbd5e1; display:block;">決策理由（100 字以內，寫入 trade_log.csv）
          <input id="ppFormReason" type="text" maxlength="100" placeholder="例如：美債殖利率回落，長天期分批加碼 0050 核心部位" style="width:100%; margin-top:4px; padding:8px 10px;" ${canWrite ? '' : 'disabled'} />
        </label>
      </div>
      <div id="ppOrderPreviewBox" style="font-size:13.5px; color:#94a3b8; background:#090e1a; padding:10px 12px; border-radius:8px; margin-bottom:10px;">
        預設動作 HOLD：不執行買賣，僅依最新收盤價結算總資產並寫入今日續抱紀錄。
      </div>
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
        <label style="font-size:13px; color:#cbd5e1; display:inline-flex; align-items:center; gap:6px; cursor:pointer;">
          <input id="ppFormForce" type="checkbox" ${canWrite ? '' : 'disabled'} />
          允許同日追加／覆寫決策紀錄（force）
        </label>
        <button id="ppFormSubmitBtn" class="btn" onclick="submitPaperPortfolioOrder()" ${canWrite ? '' : 'disabled'}>✍️ 寫入模擬帳本</button>
      </div>
      <div id="ppFormStatus" style="display:none; margin-top:10px; padding:10px 12px; border-radius:8px; font-size:13.5px;"></div>
    </div>

    <div id="ppLogCard" class="etf-clean-card">
      <div style="font-size:18px; font-weight:800; color:#f8fafc; margin-bottom:10px;">📜 每日操作與決策日誌（trade_log.csv 最近 30 筆）</div>
      <div style="overflow-x:auto;">
        <table style="font-size:13.5px;">
          <thead>
            <tr><th>日期</th><th>動作</th><th>標的</th><th style="text-align:right;">股數</th><th style="text-align:right;">成交價</th><th style="text-align:right;">手續費/稅</th><th style="text-align:right;">當日總資產</th><th style="text-align:right;">0050 基準</th><th>決策理由（100 字內）</th></tr>
          </thead>
          <tbody>${logRows}</tbody>
        </table>
      </div>
    </div>`;
}
