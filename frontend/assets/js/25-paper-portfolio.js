/* =========================================================================
   長天期台股模擬投資組合經理 (Paper Portfolio Manager) — 獨立主分頁 + 互動記帳表單
   資料來源：STATE.paper_portfolio (由 backend/paper_portfolio.py 讀取 portfolio_state.json 與 trade_log.csv)
   ========================================================================= */

let CLOUD_PORTFOLIO_WRITE = false;
let CLOUD_CAP_PROBED = false;
let PP_MARKET_CHART_SOURCE = 'TAIEX'; // 'TAIEX' | '0050'
let PP_MARKET_CHART_RANGE = 'ALL';    // '1M' | '3M' | '1Y' | 'ALL'
let PP_SELECTED_TRADE_DATE = null;
let PP_ACTIVE_SUBTAB = 'OVERVIEW';   // 'OVERVIEW' | 'LEDGER' | 'ORDER'
let PP_LOG_FILTER = 'ALL';           // 'ALL' | 'TRADES' | 'HOLD'
let PP_CLOUD_POLL_TIMER = null;

function setPpLogFilter(mode) {
  PP_LOG_FILTER = ['ALL', 'TRADES', 'HOLD'].includes(mode) ? mode : 'ALL';
  renderPaperPortfolio();
}

function ppSourceLabel(src) {
  const s = String(src || '').trim();
  const map = {
    rule_cloud: '自動量化經理',
    ai_cloud: '雲端 AI 經理',
    ai_local: '本機 AI 經理',
    web_cloud: '網頁雲端下單',
    web_local: '手動記帳',
    manual: '手動記帳',
  };
  return map[s] || (s || '系統');
}

function startCloudPortfolioSyncPoll(prevGen, prevUpdatedAt, prevLogsLen, statusElId = 'ppFormStatus') {
  if (PP_CLOUD_POLL_TIMER) {
    clearTimeout(PP_CLOUD_POLL_TIMER);
    PP_CLOUD_POLL_TIMER = null;
  }
  const maxAttempts = 15;
  let attempt = 0;

  const setPollStatus = (html) => {
    const el = document.getElementById(statusElId);
    if (!el) return;
    el.style.display = 'block';
    el.style.background = 'rgba(16,185,129,0.14)';
    el.style.border = '1px solid rgba(52,211,153,0.45)';
    el.style.color = '#6ee7b7';
    el.innerHTML = html;
  };

  const pollOnce = async () => {
    attempt += 1;
    try {
      if (typeof fetchSnapshotFile === 'function') {
        const fresh = await fetchSnapshotFile(true);
        if (fresh && fresh.paper_portfolio && fresh.paper_portfolio.state) {
          const nxtUpdated = String(fresh.paper_portfolio.state.updated_at || '');
          const nxtLogsLen = Array.isArray(fresh.paper_portfolio.logs) ? fresh.paper_portfolio.logs.length : 0;
          if (fresh.generated_at !== prevGen || nxtUpdated !== prevUpdatedAt || nxtLogsLen !== prevLogsLen) {
            PP_CLOUD_POLL_TIMER = null;
            STATE = fresh;
            PP_ACTIVE_SUBTAB = 'OVERVIEW';
            if (typeof renderAll === 'function') renderAll();
            if (typeof setAppMode === 'function') setAppMode('PORT');
            if (typeof notifyUser === 'function') notifyUser('✅ 雲端模擬帳本已部署完成並自動同步畫面！', 'success');
            return;
          }
        }
      }
    } catch (e) {}
    if (attempt < maxAttempts) {
      setPollStatus(`⏳ 已送出至 GitHub Actions，背景寫入與部署中（自動偵測進度 ${attempt}/${maxAttempts}）… `
        + `<button type="button" class="btn btn-outline btn-sm" style="margin-left:8px;" onclick="reloadPaperPortfolioPage()">🔄 立即重整</button>`);
      PP_CLOUD_POLL_TIMER = setTimeout(pollOnce, 10000);
    } else {
      PP_CLOUD_POLL_TIMER = null;
      setPollStatus('⌛ 雲端部署仍在進行中，請點擊右側按鈕手動重整確認最新帳本：'
        + `<button type="button" class="btn btn-outline btn-sm" style="margin-left:8px;" onclick="reloadPaperPortfolioPage()">🔄 重新整理頁面</button>`);
    }
  };
  PP_CLOUD_POLL_TIMER = setTimeout(pollOnce, 10000);
}

function switchPpSubTab(tabKey) {
  PP_ACTIVE_SUBTAB = ['OVERVIEW', 'LEDGER', 'ORDER'].includes(tabKey) ? tabKey : 'OVERVIEW';
  ['OVERVIEW', 'LEDGER', 'ORDER'].forEach(k => {
    const b = document.getElementById('ppSubTab_' + k);
    const p = document.getElementById('ppSubPanel_' + k);
    if (b) b.classList.toggle('active', k === PP_ACTIVE_SUBTAB);
    if (p) p.classList.toggle('active', k === PP_ACTIVE_SUBTAB);
  });
}

function setPpMarketChartSource(src) {
  PP_MARKET_CHART_SOURCE = src === '0050' ? '0050' : 'TAIEX';
  renderPaperPortfolio();
}

function setPpMarketChartRange(rng) {
  PP_MARKET_CHART_RANGE = ['1M', '3M', '1Y', 'ALL'].includes(rng) ? rng : 'ALL';
  renderPaperPortfolio();
}

function selectPpTradeMarker(dateStr) {
  PP_SELECTED_TRADE_DATE = dateStr || null;
  renderPaperPortfolio();
}

function ppToIsoDate(val) {
  const s = String(val || '').trim();
  if (/^\d{4}-\d{2}-\d{2}/.test(s)) return s.slice(0, 10);
  if (/^\d{7}$/.test(s)) {
    const y = parseInt(s.slice(0, 3), 10) + 1911;
    return `${y}-${s.slice(3, 5)}-${s.slice(5, 7)}`;
  }
  if (/^\d{8}$/.test(s)) return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`;
  return null;
}

function ppGetMarketSeries(pp, source, range) {
  let pts = [];
  if (source === '0050') {
    const etfs = (STATE && STATE.etf_center && STATE.etf_center.etfs) || [];
    const e50 = etfs.find(e => e.etf_code === '0050');
    const raw = (e50 && e50.live && Array.isArray(e50.live.curve)) ? e50.live.curve : [];
    pts = raw
      .map(p => [ppToIsoDate(p[0]), Number(p[1])])
      .filter(p => p[0] && Number.isFinite(p[1]) && p[1] > 0);
  } else {
    const raw = (pp && Array.isArray(pp.taiex_series) && pp.taiex_series.length)
      ? pp.taiex_series
      : ((STATE && STATE.live_indices) || [])
          .filter(r => r.index_name === '發行量加權股價指數')
          .map(r => [r.trade_date, r.close_index]);
    const byDate = {};
    raw.forEach(p => {
      const d = ppToIsoDate(p[0]);
      const v = Number(p[1]);
      if (d && Number.isFinite(v) && v > 0) byDate[d] = v;
    });
    pts = Object.keys(byDate).sort().map(d => [d, byDate[d]]);
  }
  const limMap = { '1M': 22, '3M': 66, '1Y': 252 };
  const lim = limMap[range];
  if (lim && pts.length > lim) pts = pts.slice(-lim);
  return pts;
}

function ppGroupTradeLogs(logs) {
  const byDate = {};
  (logs || []).forEach(r => {
    const act = String(r.action || '').toUpperCase();
    if (act !== 'BUY' && act !== 'SELL') return;
    const d = ppToIsoDate(r.date);
    if (!d) return;
    if (!byDate[d]) {
      byDate[d] = { date: d, items: [], hasBuy: false, hasSell: false, tickersBuy: [], tickersSell: [], reason: r.reason || '' };
    }
    byDate[d].items.push(r);
    if (act === 'BUY') {
      byDate[d].hasBuy = true;
      if (r.ticker && !byDate[d].tickersBuy.includes(r.ticker)) byDate[d].tickersBuy.push(r.ticker);
    } else {
      byDate[d].hasSell = true;
      if (r.ticker && !byDate[d].tickersSell.includes(r.ticker)) byDate[d].tickersSell.push(r.ticker);
    }
  });
  return Object.keys(byDate).sort().map(d => byDate[d]);
}

function paperPortfolioMarketChart(pp) {
  const pts = ppGetMarketSeries(pp, PP_MARKET_CHART_SOURCE, PP_MARKET_CHART_RANGE);
  const groups = ppGroupTradeLogs(pp && pp.logs);
  if (!pts.length) {
    return `<div style="padding:16px; border-radius:10px; background:#090e1a; border:1px dashed #334155; color:#94a3b8; font-size:14px;">
      尚無足夠的「${PP_MARKET_CHART_SOURCE === '0050' ? '0050' : '台股加權指數'}」收盤走勢資料，待排程同步後自動顯示。
    </div>`;
  }

  const W = 920, H = 300, PL = 68, PR = 26, PT = 30, PB = 34;
  const vals = pts.map(p => p[1]);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  if (hi - lo < 1e-6) { lo *= 0.99; hi *= 1.01; }
  const pad = (hi - lo) * 0.14;
  lo -= pad;
  hi += pad;
  const n = pts.length;
  const x = i => PL + (n === 1 ? (W - PL - PR) / 2 : i * (W - PL - PR) / (n - 1));
  const y = v => PT + (hi - v) * (H - PT - PB) / (hi - lo);
  const fmtY = v => PP_MARKET_CHART_SOURCE === '0050' ? v.toFixed(1) : Math.round(v).toLocaleString('zh-TW');

  const grid = [0, 1, 2, 3, 4].map(t => {
    const v = lo + (hi - lo) * t / 4;
    return `<line x1="${PL}" x2="${W - PR}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}" stroke="rgba(255,255,255,.08)"/>
            <text x="${PL - 8}" y="${(y(v) + 4).toFixed(1)}" font-size="11" fill="#9aabc6" text-anchor="end">${fmtY(v)}</text>`;
  }).join('');

  const linePts = pts.map((p, i) => `${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(' ');
  const baseY = (H - PB).toFixed(1);
  const areaPts = n >= 2
    ? `${x(0).toFixed(1)},${baseY} ${linePts} ${x(n - 1).toFixed(1)},${baseY}`
    : '';

  // X 軸均分刻度 (最多 6 個)
  const tickStep = Math.max(1, Math.ceil(n / 6));
  const xTicks = [];
  for (let i = 0; i < n; i += tickStep) xTicks.push(i);
  if (xTicks[xTicks.length - 1] !== n - 1) xTicks.push(n - 1);
  const xLabels = xTicks.map(i => {
    const anchor = i === 0 ? 'start' : (i === n - 1 ? 'end' : 'middle');
    return `<text x="${x(i).toFixed(1)}" y="${H - 10}" font-size="11" fill="#9aabc6" text-anchor="${anchor}">${esc(pts[i][0].slice(5))}</text>`;
  }).join('');

  // 將買賣點對齊到對應或最接近的圖表日期
  const firstD = pts[0][0], lastD = pts[n - 1][0];
  const visibleMarkers = [];
  groups.forEach(g => {
    if (g.date < firstD || g.date > lastD) return;
    let idx = pts.findIndex(p => p[0] === g.date);
    if (idx === -1) {
      let bestDist = Infinity;
      pts.forEach((p, i) => {
        const dist = Math.abs(Date.parse(p[0]) - Date.parse(g.date));
        if (dist < bestDist) { bestDist = dist; idx = i; }
      });
    }
    if (idx !== -1) visibleMarkers.push({ group: g, idx, closeVal: pts[idx][1] });
  });

  if (!PP_SELECTED_TRADE_DATE || !groups.some(g => g.date === PP_SELECTED_TRADE_DATE)) {
    PP_SELECTED_TRADE_DATE = groups.length ? groups[groups.length - 1].date : null;
  }

  const markersSvg = visibleMarkers.map((m, mIdx) => {
    const g = m.group;
    const cx = x(m.idx);
    const cy = y(m.closeVal);
    const isSelected = g.date === PP_SELECTED_TRADE_DATE;
    const color = (g.hasBuy && g.hasSell) ? '#f59e0b' : (g.hasBuy ? '#10b981' : '#fb7185');
    const shortTag = (g.hasBuy && g.hasSell)
      ? `${g.date.slice(5)} 調`
      : (g.hasBuy ? `${g.date.slice(5)} 買 ${g.tickersBuy.join(',')}` : `${g.date.slice(5)} 賣 ${g.tickersSell.join(',')}`);
    const tipText = `${g.date} | ${PP_MARKET_CHART_SOURCE === '0050' ? '0050' : '大盤'} ${fmtY(m.closeVal)} | ${g.items.map(it => `${it.action} ${it.ticker} ${it.shares}股`).join('、')}`;

    let shapeSvg = '';
    if (g.hasBuy && g.hasSell) {
      shapeSvg = `<polygon points="${cx},${cy - 8} ${cx + 8},${cy} ${cx},${cy + 8} ${cx - 8},${cy}" fill="${color}" stroke="#0b1120" stroke-width="1.8"/>`;
    } else if (g.hasBuy) {
      shapeSvg = `<polygon points="${cx},${cy - 8} ${cx - 7.5},${cy + 6} ${cx + 7.5},${cy + 6}" fill="${color}" stroke="#0b1120" stroke-width="1.8"/>`;
    } else {
      shapeSvg = `<polygon points="${cx},${cy + 8} ${cx - 7.5},${cy - 6} ${cx + 7.5},${cy - 6}" fill="${color}" stroke="#0b1120" stroke-width="1.8"/>`;
    }

    const preferAbove = (mIdx % 2 === 0 && cy - 26 > PT) || (cy + 28 >= H - PB);
    const ly = preferAbove ? Math.max(PT + 10, cy - 16) : Math.min(H - PB - 8, cy + 22);
    const anchor = cx > W - 150 ? 'end' : (cx < PL + 90 ? 'start' : 'middle');

    return `<g style="cursor:pointer;" onclick="selectPpTradeMarker('${esc(g.date)}')">
      <title>${esc(tipText)}</title>
      <line x1="${cx.toFixed(1)}" x2="${cx.toFixed(1)}" y1="${PT}" y2="${H - PB}" stroke="${color}" stroke-opacity="${isSelected ? '0.55' : '0.25'}" stroke-dasharray="3 3"/>
      ${isSelected ? `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="13" fill="none" stroke="${color}" stroke-width="2" stroke-opacity="0.7"/>` : ''}
      ${shapeSvg}
      <text x="${cx.toFixed(1)}" y="${ly.toFixed(1)}" font-size="11.5" font-weight="700" fill="${color}" text-anchor="${anchor}">${esc(shortTag)}</text>
    </g>`;
  }).join('');

  const lastPt = pts[n - 1];
  const latestMarker = `<circle cx="${x(n - 1).toFixed(1)}" cy="${y(lastPt[1]).toFixed(1)}" r="3.5" fill="#38bdf8"/>`;

  const pillsHtml = groups.length
    ? `<div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center; margin-top:10px;">
        <span style="font-size:12.5px; color:#94a3b8;">點選買賣點查看明細：</span>
        ${groups.slice(-12).reverse().map(g => {
          const active = g.date === PP_SELECTED_TRADE_DATE;
          const col = (g.hasBuy && g.hasSell) ? '#f59e0b' : (g.hasBuy ? '#10b981' : '#fb7185');
          const lbl = `${g.date} ${g.hasBuy ? '買' : ''}${g.hasSell ? '賣' : ''} ${(g.hasBuy ? g.tickersBuy : g.tickersSell).join('/')}`;
          return `<button type="button" class="btn btn-sm ${active ? '' : 'btn-outline'}" style="${active ? `background:${col}28; border-color:${col}; color:#fff;` : `border-color:${col}66; color:${col};`}" onclick="selectPpTradeMarker('${esc(g.date)}')">${esc(lbl)}</button>`;
        }).join('')}
      </div>`
    : `<div style="margin-top:8px; font-size:13px; color:#94a3b8;">目前尚無買進／賣出成交紀錄，未來執行 BUY 或 SELL 時將自動於走勢圖標出 ▲／▼ 位置。</div>`;

  const selGroup = groups.find(g => g.date === PP_SELECTED_TRADE_DATE);
  let detailHtml = '';
  if (selGroup) {
    const matchedPt = pts.find(p => p[0] === selGroup.date);
    const levelNote = matchedPt
      ? `${PP_MARKET_CHART_SOURCE === '0050' ? '0050 收盤' : '加權指數收盤'}：<strong>${fmtY(matchedPt[1])}</strong>`
      : '該交易日未落於目前顯示區間';
    const itemsHtml = selGroup.items.map(it =>
      `<span class="badge" style="background:#0f172a; border:1px solid #334155; margin-right:6px; margin-bottom:4px;">${ppActionBadge(it.action)} <strong>${esc(it.ticker)}</strong> ${esc(it.name || '')} ${Number(it.shares || 0).toLocaleString('zh-TW')}股 @ ${Number(it.price || 0).toFixed(2)}（稅費 ${ppFmtTwd(Number(it.fee || 0) + Number(it.tax || 0))}）<span style="color:#94a3b8; margin-left:4px;">｜${esc(ppSourceLabel(it.decision_source))}</span></span>`
    ).join('');
    const uniqueReasons = Array.from(new Set(selGroup.items.map(it => String(it.reason || '').trim()).filter(Boolean)));
    const reasonBlock = uniqueReasons.length > 1
      ? `<div style="display:flex; flex-direction:column; gap:4px;">${selGroup.items.map(it => {
          const lbl = String(it.action || '').toUpperCase() === 'SELL' ? '賣出理由' : '買入理由';
          return `<div style="color:#cbd5e1;"><strong>${esc(it.ticker)} ${lbl}：</strong>${esc(it.reason || '')}</div>`;
        }).join('')}</div>`
      : `<div style="color:#cbd5e1;"><strong>決策理由：</strong>${esc(uniqueReasons[0] || selGroup.reason || '')}</div>`;
    detailHtml = `<div class="pp-marker-detail">
      <div class="pp-panel-head" style="margin-bottom:6px;">
        <strong>📌 ${esc(selGroup.date)} 交易明細</strong>
        <span style="color:#7dd3fc;">${levelNote}</span>
      </div>
      <div style="margin-bottom:6px;">${itemsHtml}</div>
      ${reasonBlock}
    </div>`;
  }

  const groupsByDate = {};
  groups.forEach(g => { groupsByDate[g.date] = g; });
  window.__PP_MARKET_CHART__ = { pts, W, H, PL, PR, PT, PB, source: PP_MARKET_CHART_SOURCE, groupsByDate };

  return `
    <div class="pp-chart-wrap" id="ppMarketChartWrap">
      <svg id="ppMarketSvg" viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="大盤走勢與模擬買賣點標記圖" style="max-width:920px; display:block;"
        onmousemove="onPpMarketHover(event)" ontouchmove="onPpMarketHover(event)" onmouseleave="onPpMarketLeave()">
        ${grid}
        ${areaPts ? `<polygon points="${areaPts}" fill="rgba(56,189,248,0.10)"/>` : ''}
        <polyline points="${linePts}" fill="none" stroke="#38bdf8" stroke-width="2.3"/>
        ${latestMarker}
        ${markersSvg}
        <line id="ppMarketCrossX" x1="0" x2="0" y1="${PT}" y2="${H - PB}" stroke="#e2e8f0" stroke-opacity="0.55" stroke-dasharray="3 3" style="display:none; pointer-events:none;"/>
        <circle id="ppMarketHoverDot" cx="0" cy="0" r="5" fill="#38bdf8" stroke="#0b1120" stroke-width="2" style="display:none; pointer-events:none;"/>
        ${xLabels}
      </svg>
      <div id="ppMarketTooltip" class="pp-chart-tooltip"></div>
    </div>
    ${pillsHtml}
    ${detailHtml}`;
}

function ppGetPointerX(evt, svg) {
  const rect = svg.getBoundingClientRect();
  if (!rect || rect.width <= 0) return null;
  const pt = (evt.touches && evt.touches[0]) ? evt.touches[0] : evt;
  if (!pt || !Number.isFinite(pt.clientX)) return null;
  return { clientX: pt.clientX, rect };
}

function onPpMarketHover(evt) {
  const meta = window.__PP_MARKET_CHART__;
  const svg = document.getElementById('ppMarketSvg');
  const tip = document.getElementById('ppMarketTooltip');
  const cross = document.getElementById('ppMarketCrossX');
  const dot = document.getElementById('ppMarketHoverDot');
  if (!meta || !svg || !tip || !meta.pts.length) return;
  const info = ppGetPointerX(evt, svg);
  if (!info) return;
  const viewX = ((info.clientX - info.rect.left) / info.rect.width) * meta.W;
  const plotW = meta.W - meta.PL - meta.PR;
  const n = meta.pts.length;
  const rawIdx = n === 1 ? 0 : Math.round(((viewX - meta.PL) / plotW) * (n - 1));
  const idx = Math.max(0, Math.min(n - 1, rawIdx));
  const vals = meta.pts.map(p => p[1]);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  if (hi - lo < 1e-6) { lo *= 0.99; hi *= 1.01; }
  const pad = (hi - lo) * 0.14;
  lo -= pad; hi += pad;
  const cx = meta.PL + (n === 1 ? plotW / 2 : idx * plotW / (n - 1));
  const cy = meta.PT + (hi - meta.pts[idx][1]) * (meta.H - meta.PT - meta.PB) / (hi - lo);
  if (cross) {
    cross.setAttribute('x1', cx.toFixed(1));
    cross.setAttribute('x2', cx.toFixed(1));
    cross.style.display = 'inline';
  }
  if (dot) {
    dot.setAttribute('cx', cx.toFixed(1));
    dot.setAttribute('cy', cy.toFixed(1));
    dot.style.display = 'inline';
  }
  const [dt, val] = meta.pts[idx];
  const prev = idx > 0 ? meta.pts[idx - 1][1] : null;
  const chgPct = (prev && prev > 0) ? ((val / prev - 1) * 100) : null;
  const valTxt = meta.source === '0050' ? val.toFixed(2) : Math.round(val).toLocaleString('zh-TW');
  const chgTxt = chgPct != null ? ` (${chgPct >= 0 ? '+' : ''}${chgPct.toFixed(2)}%)` : '';
  const grp = meta.groupsByDate && meta.groupsByDate[dt];
  const tradeLine = grp
    ? `<div style="margin-top:3px; color:#fbbf24;">📌 ${esc(grp.items.map(it => `${it.action} ${it.ticker} ${it.shares}股`).join('、'))}</div>`
    : '';
  tip.innerHTML = `<div style="font-weight:700; color:#f8fafc;">${esc(dt)}</div>
    <div>${meta.source === '0050' ? '0050' : '加權指數'}：<strong>${esc(valTxt)}</strong>${esc(chgTxt)}</div>${tradeLine}`;
  const pctLeft = (cx / meta.W) * 100;
  tip.style.left = pctLeft > 65 ? 'auto' : `${Math.max(2, pctLeft + 2)}%`;
  tip.style.right = pctLeft > 65 ? `${Math.max(2, 100 - pctLeft + 2)}%` : 'auto';
  tip.style.display = 'block';
}

function onPpMarketLeave() {
  ['ppMarketCrossX', 'ppMarketHoverDot', 'ppMarketTooltip'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.display = 'none';
  });
}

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
    BUY: ['pp-badge pp-badge-buy', 'BUY 買進'],
    SELL: ['pp-badge pp-badge-sell', 'SELL 賣出'],
    REBALANCE: ['pp-badge pp-badge-div', 'REBALANCE 再平衡'],
    HOLD: ['pp-badge pp-badge-hold', 'HOLD 續抱'],
  };
  const cfg = map[act] || map.HOLD;
  return `<span class="${cfg[0]}">${esc(cfg[1])}</span>`;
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

  window.__PP_CURVE_CHART__ = {
    dates: curve.dates, pArr, bArr,
    pNav: curve.portfolio_nav || [], bNav: curve.benchmark_0050_nav || [],
    W, H, PL, PR, PT, PB, lo, hi,
  };
  const first = curve.dates[0], last = curve.dates[n - 1];
  return `<div class="pp-chart-wrap" id="ppCurveChartWrap">
    <svg id="ppCurveSvg" viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="模擬投組與 0050 含息基準累積報酬對照" style="max-width:900px; display:block;"
      onmousemove="onPpCurveHover(event)" ontouchmove="onPpCurveHover(event)" onmouseleave="onPpCurveLeave()">
      ${grid}${zeroLine}
      ${poly(bArr, '#94a3b8', true)}
      ${poly(pArr, '#10b981', false)}
      <line id="ppCurveCrossX" x1="0" x2="0" y1="${PT}" y2="${H - PB}" stroke="#e2e8f0" stroke-opacity="0.55" stroke-dasharray="3 3" style="display:none; pointer-events:none;"/>
      <circle id="ppCurveDotB" cx="0" cy="0" r="4.5" fill="#94a3b8" stroke="#0b1120" stroke-width="1.8" style="display:none; pointer-events:none;"/>
      <circle id="ppCurveDotP" cx="0" cy="0" r="5" fill="#10b981" stroke="#0b1120" stroke-width="1.8" style="display:none; pointer-events:none;"/>
      <text x="${PL}" y="${H - 6}" font-size="11" fill="#9aabc6">${esc(first)}</text>
      <text x="${W - PR}" y="${H - 6}" font-size="11" fill="#9aabc6" text-anchor="end">${esc(last)}</text>
    </svg>
    <div id="ppCurveTooltip" class="pp-chart-tooltip"></div>
  </div>`;
}

function onPpCurveHover(evt) {
  const meta = window.__PP_CURVE_CHART__;
  const svg = document.getElementById('ppCurveSvg');
  const tip = document.getElementById('ppCurveTooltip');
  const cross = document.getElementById('ppCurveCrossX');
  const dotP = document.getElementById('ppCurveDotP');
  const dotB = document.getElementById('ppCurveDotB');
  if (!meta || !svg || !tip || !meta.dates.length) return;
  const info = ppGetPointerX(evt, svg);
  if (!info) return;
  const viewX = ((info.clientX - info.rect.left) / info.rect.width) * meta.W;
  const plotW = meta.W - meta.PL - meta.PR;
  const n = meta.dates.length;
  const idx = Math.max(0, Math.min(n - 1, n === 1 ? 0 : Math.round(((viewX - meta.PL) / plotW) * (n - 1))));
  const cx = meta.PL + (n === 1 ? plotW / 2 : idx * plotW / (n - 1));
  const pRet = Number(meta.pArr[idx]);
  const bRet = Number(meta.bArr[idx]);
  const yOf = v => meta.PT + (meta.hi - v) * (meta.H - meta.PT - meta.PB) / (meta.hi - meta.lo);
  if (cross) { cross.setAttribute('x1', cx.toFixed(1)); cross.setAttribute('x2', cx.toFixed(1)); cross.style.display = 'inline'; }
  if (dotP && Number.isFinite(pRet)) { dotP.setAttribute('cx', cx.toFixed(1)); dotP.setAttribute('cy', yOf(pRet).toFixed(1)); dotP.style.display = 'inline'; }
  if (dotB && Number.isFinite(bRet)) { dotB.setAttribute('cx', cx.toFixed(1)); dotB.setAttribute('cy', yOf(bRet).toFixed(1)); dotB.style.display = 'inline'; }
  const alpha = (Number.isFinite(pRet) && Number.isFinite(bRet)) ? (pRet - bRet) : null;
  const pNavTxt = meta.pNav[idx] != null ? `（${ppFmtTwd(meta.pNav[idx])}）` : '';
  const bNavTxt = meta.bNav[idx] != null ? `（${ppFmtTwd(meta.bNav[idx])}）` : '';
  tip.innerHTML = `<div style="font-weight:700; color:#f8fafc;">${esc(meta.dates[idx])}</div>
    <div style="color:#6ee7b7;">模擬投組：${Number.isFinite(pRet) ? `${pRet >= 0 ? '+' : ''}${pRet.toFixed(2)}%` : 'N/A'} ${esc(pNavTxt)}</div>
    <div style="color:#cbd5e1;">0050 基準：${Number.isFinite(bRet) ? `${bRet >= 0 ? '+' : ''}${bRet.toFixed(2)}%` : 'N/A'} ${esc(bNavTxt)}</div>
    ${alpha != null ? `<div style="color:#7dd3fc;">超額 Alpha：<strong>${alpha >= 0 ? '+' : ''}${alpha.toFixed(2)}%</strong></div>` : ''}`;
  const pctLeft = (cx / meta.W) * 100;
  tip.style.left = pctLeft > 65 ? 'auto' : `${Math.max(2, pctLeft + 2)}%`;
  tip.style.right = pctLeft > 65 ? `${Math.max(2, 100 - pctLeft + 2)}%` : 'auto';
  tip.style.display = 'block';
}

function onPpCurveLeave() {
  ['ppCurveCrossX', 'ppCurveDotP', 'ppCurveDotB', 'ppCurveTooltip'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.display = 'none';
  });
}

function buildPaperPortfolioCsv(logs) {
  const cols = [
    'date', 'action', 'ticker', 'name', 'shares', 'price', 'gross_amount', 'fee', 'tax',
    'net_cash_flow', 'cash_after', 'total_nav', 'cum_return_pct',
    'benchmark_0050_nav', 'benchmark_0050_return_pct', 'alpha_pct', 'decision_source', 'reason',
  ];
  const escCsv = val => {
    const s = String(val == null ? '' : val);
    return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const rows = Array.isArray(logs) ? [...logs].reverse() : [];
  const lines = [cols.join(',')];
  rows.forEach(r => { lines.push(cols.map(c => escCsv(r[c])).join(',')); });
  return '\uFEFF' + lines.join('\r\n') + '\r\n';
}

function exportPaperPortfolioCsv() {
  const _notify = (m, k) => (typeof notifyUser === 'function' ? notifyUser(m, k) : null);
  const pp = STATE && STATE.paper_portfolio;
  const logs = (pp && Array.isArray(pp.logs)) ? pp.logs : [];
  const asOf = (pp && pp.state && pp.state.totals && pp.state.totals.as_of_date) || 'latest';
  const csv = buildPaperPortfolioCsv(logs);
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `twfin_paper_portfolio_log_${asOf}.csv`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
  _notify('✅ 已匯出模擬投組帳本 CSV', 'success');
}

const PP_V2_BAND_PROFILES = {
  narrow: {
    label: '窄區間 (Narrow)',
    market_cap: [40.0, 47.5, 55.0],
    semi_core: [15.0, 22.5, 30.0],
    high_div: [22.5, 30.0, 37.5],
  },
  standard: {
    label: '標準區間 (Standard)',
    market_cap: [30.0, 47.5, 65.0],
    semi_core: [10.0, 22.5, 40.0],
    high_div: [15.0, 30.0, 45.0],
  },
  wide: {
    label: '寬區間 (Wide)',
    market_cap: [25.0, 47.5, 70.0],
    semi_core: [5.0, 22.5, 45.0],
    high_div: [10.0, 30.0, 55.0],
  },
};

const PP_V2_DEFAULTS = {
  mode: 'v2_flexible_full',
  band_profile: 'standard',
  regime_tilt: 'auto',
  cooldown_trading_days: 30,
  min_trade_amount_twd: 60000,
  min_drift_pct: 6.0,
  dividend_reinvest_threshold_twd: 3000,
  tsmc_soft_warning_pct: 45.0,
  high_div_mix: { '00713': 0.70, '0056': 0.30 },
  keep_legacy_2330: true,
};

function ppResolveV2Config(pp) {
  const st = pp && pp.state;
  const raw = (pp && pp.v2_config) || (st && st.policy && st.policy.v2_config) || null;
  if (!raw || typeof raw !== 'object') {
    return Object.assign({}, PP_V2_DEFAULTS, { high_div_mix: Object.assign({}, PP_V2_DEFAULTS.high_div_mix) });
  }
  return Object.assign(
    {},
    PP_V2_DEFAULTS,
    raw,
    {
      high_div_mix: (raw.high_div_mix && typeof raw.high_div_mix === 'object')
        ? Object.assign({}, raw.high_div_mix)
        : Object.assign({}, PP_V2_DEFAULTS.high_div_mix),
    }
  );
}

function renderPpAllocationBars(st, pp) {
  const tot = (st && st.totals) || {};
  const nav = Number(tot.total_nav_twd || st.initial_capital_twd || 1000000);
  const holdings = Object.values((st && st.holdings) || {});
  const cfg = ppResolveV2Config(pp || { state: st });

  if (cfg.mode === 'v1_legacy') {
    const buckets = [
      { label: '市值型核心 (0050 / 006208)', target: 40, color: '#38bdf8', codes: ['0050', '006208'], val: 0 },
      { label: '核心半導體 (0052 / 2330 / 00891)', target: 20, color: '#a78bfa', codes: ['0052', '2330', '00891'], val: 0 },
      { label: '高股息現金流 (00713 / 0056 / 00878 / 00919)', target: 20, color: '#10b981', codes: ['00713', '0056', '00878', '00919'], val: 0 },
    ];
    let otherVal = 0;
    holdings.forEach(h => {
      const mv = Number(h.market_value_twd || 0);
      const b = buckets.find(x => x.codes.includes(h.ticker));
      if (b) b.val += mv;
      else otherVal += mv;
    });
    buckets.push({ label: '防禦可用現金', target: 20, color: '#f59e0b', codes: [], val: Number(st.cash_twd || 0) });
    if (otherVal > 0) buckets.push({ label: '其他部位', target: 0, color: '#94a3b8', codes: [], val: otherVal });
    const rowsHtml = buckets.map(b => {
      const pct = nav > 0 ? Math.max(0, (b.val / nav) * 100) : 0;
      const diff = pct - b.target;
      const diffTxt = Math.abs(diff) < 1.5
        ? '<span class="badge badge-grade-A">均衡</span>'
        : (diff < 0
          ? `<span class="badge badge-grade-B">缺口 ${Math.abs(diff).toFixed(1)}%</span>`
          : `<span class="badge badge-grade-C">超配 +${diff.toFixed(1)}%</span>`);
      const widthPct = Math.min(100, (pct / 60) * 100);
      const targetLeft = Math.min(100, (b.target / 60) * 100);
      return `<div class="pp-alloc-row">
        <div class="pp-alloc-head">
          <span><strong>${esc(b.label)}</strong></span>
          <span>${pct.toFixed(1)}% / 目標 ${b.target}%（${ppFmtTwd(b.val)}） ${diffTxt}</span>
        </div>
        <div class="pp-alloc-track">
          <div class="pp-alloc-fill" style="width:${widthPct.toFixed(1)}%; background:${b.color};"></div>
          ${b.target > 0 ? `<div class="pp-alloc-target" style="left:${targetLeft.toFixed(1)}%;" title="目標權重 ${b.target}%"></div>` : ''}
        </div>
      </div>`;
    }).join('');
    return `<div id="ppAllocCard" class="pp-panel">
      <div class="pp-panel-head" style="margin-bottom:8px;">
        <div>
          <div class="pp-panel-title">目標配置 vs 目前資產比例（v1 舊版 40 / 20 / 20 / 20）</div>
          <div class="pp-panel-desc">白色虛線為策略目標權重</div>
        </div>
        <span class="badge badge-grade-B">總資產 ${ppFmtTwd(nav)}</span>
      </div>
      <div class="pp-alloc-list">${rowsHtml}</div>
    </div>`;
  }

  // v2 彈性滿倉三大類彈性區間進度條（現況 vs Min / Dynamic Target / Max）
  const diag = (pp && pp.v2_diagnostics) || {};
  const diagCats = diag.categories || {};
  const prof = PP_V2_BAND_PROFILES[cfg.band_profile] || PP_V2_BAND_PROFILES.standard;
  const reg = diag.regime || {};
  const regTargets = reg.target_weights || {};

  const v2Defs = [
    { key: 'market_cap', label: '市值型核心 (0050 / 006208)', color: '#38bdf8', codes: ['0050', '006208'] },
    { key: 'semi_core', label: '半導體核心 (0052 優先；保留既有 2330)', color: '#a78bfa', codes: ['0052', '2330', '00891'] },
    { key: 'high_div', label: '高股息防禦 (00713 70% / 0056 30%)', color: '#10b981', codes: ['00713', '0056', '00878', '00919'] },
  ];
  const scaleMax = 75;
  const rowsHtml = v2Defs.map(def => {
    const dc = diagCats[def.key];
    const bandArr = prof[def.key] || [0, 33.3, 100];
    const minP = dc && dc.min_pct != null ? Number(dc.min_pct) : bandArr[0];
    const maxP = dc && dc.max_pct != null ? Number(dc.max_pct) : bandArr[2];
    const tgtP = dc && dc.target_pct != null
      ? Number(dc.target_pct)
      : (regTargets[def.key] != null ? Number(regTargets[def.key]) : bandArr[1]);
    let mv = dc && dc.market_value_twd != null ? Number(dc.market_value_twd) : 0;
    if (!dc) {
      holdings.forEach(h => { if (def.codes.includes(h.ticker)) mv += Number(h.market_value_twd || 0); });
    }
    const curP = dc && dc.current_pct != null ? Number(dc.current_pct) : (nav > 0 ? (mv / nav) * 100 : 0);
    const diff = curP - tgtP;
    const diffTxt = Math.abs(diff) < 1.5
      ? '<span class="badge badge-grade-A">貼近重心</span>'
      : (diff < 0
        ? `<span class="badge badge-grade-B">缺口 ${Math.abs(diff).toFixed(1)}%</span>`
        : `<span class="badge badge-grade-C">超配 +${diff.toFixed(1)}%</span>`);
    const bandLeft = Math.min(100, (minP / scaleMax) * 100);
    const bandWidth = Math.max(0, Math.min(100, (maxP / scaleMax) * 100) - bandLeft);
    const fillW = Math.min(100, Math.max(0, (curP / scaleMax) * 100));
    const tgtLeft = Math.min(100, (tgtP / scaleMax) * 100);
    return `<div class="pp-alloc-row">
      <div class="pp-alloc-head">
        <span><strong>${esc(def.label)}</strong></span>
        <span>現況 <strong>${curP.toFixed(1)}%</strong> ｜ 目標 <strong>${tgtP.toFixed(1)}%</strong> ｜ 區間 [${minP.toFixed(0)}%–${maxP.toFixed(0)}%]（${ppFmtTwd(mv)}） ${diffTxt}</span>
      </div>
      <div class="pp-alloc-track" style="position:relative;">
        <div style="position:absolute; top:0; bottom:0; left:${bandLeft.toFixed(1)}%; width:${bandWidth.toFixed(1)}%; background:rgba(148,163,184,0.18); border-left:1px dashed rgba(148,163,184,0.55); border-right:1px dashed rgba(148,163,184,0.55);" title="彈性區間 ${minP.toFixed(1)}% ~ ${maxP.toFixed(1)}%"></div>
        <div class="pp-alloc-fill" style="position:relative; z-index:1; width:${fillW.toFixed(1)}%; background:${def.color}; opacity:0.9;"></div>
        <div class="pp-alloc-target" style="left:${tgtLeft.toFixed(1)}%; z-index:2;" title="當下 Regime 目標重心 ${tgtP.toFixed(1)}%"></div>
      </div>
    </div>`;
  }).join('');

  const cashVal = Number(st.cash_twd || 0);
  const cashPct = nav > 0 ? (cashVal / nav) * 100 : 100;
  const regLabel = reg.label || '中性均衡';
  const regScore = reg.effective_regime_score != null ? Number(reg.effective_regime_score) : 0;

  return `<div id="ppAllocCard" class="pp-panel">
    <div class="pp-panel-head" style="margin-bottom:8px;">
      <div>
        <div class="pp-panel-title">v2 彈性滿倉三大類區間進度條（現況 vs Min / Target / Max）</div>
        <div class="pp-panel-desc">淺灰帶為彈性區間 [${esc(cfg.band_profile)}]，白色標線為當下 Regime（${esc(regLabel)} ${regScore >= 0 ? '+' : ''}${regScore.toFixed(2)}）動態目標重心；待投入現金 ${ppFmtTwd(cashVal)}（${cashPct.toFixed(1)}%）</div>
      </div>
      <span class="badge badge-grade-A">總資產 ${ppFmtTwd(nav)}</span>
    </div>
    <div class="pp-alloc-list">${rowsHtml}</div>
  </div>`;
}

function renderPpV2PolicyPanel(st, pp, canWrite, isLiveApi) {
  const cfg = ppResolveV2Config(pp);
  const diag = (pp && pp.v2_diagnostics) || {};
  const reg = diag.regime || {};
  const rm = (pp && pp.risk_metrics) || {};
  const tsmc = diag.tsmc_lookthrough || {
    tsmc_lookthrough_pct: rm.tsmc_lookthrough_pct != null ? rm.tsmc_lookthrough_pct : 0,
    soft_warning_pct: cfg.tsmc_soft_warning_pct,
    orange_warning_pct: 52.0,
    warning_level: rm.tsmc_warning_level || 'normal',
    warning_label: rm.tsmc_warning_label || '正常',
    breakdown: rm.tsmc_lookthrough_breakdown || [],
  };
  const shadow = diag.bfi82u_shadow || { active_in_weights: false, foreign_5d_bil: null, shadow_score: null };

  const tsmcPct = Number(tsmc.tsmc_lookthrough_pct || 0);
  const softWarn = Number(tsmc.soft_warning_pct || cfg.tsmc_soft_warning_pct || 45);
  const orangeWarn = Number(tsmc.orange_warning_pct || 52);
  const tsmcLvl = tsmc.warning_level || (tsmcPct >= orangeWarn ? 'orange' : (tsmcPct >= softWarn ? 'yellow' : 'normal'));
  const tsmcLight = tsmcLvl === 'orange'
    ? { icon: '🟠', label: '橘燈建議覆核', color: '#fb923c', badgeCls: 'badge-lvlR' }
    : (tsmcLvl === 'yellow'
      ? { icon: '🟡', label: '黃燈軟警戒', color: '#fbbf24', badgeCls: 'badge-grade-C' }
      : { icon: '🟢', label: '綠燈正常', color: '#10b981', badgeCls: 'badge-grade-A' });
  const tsmcScale = 70;
  const tsmcW = Math.min(100, Math.max(0, (tsmcPct / tsmcScale) * 100));
  const softLeft = Math.min(100, (softWarn / tsmcScale) * 100);
  const orangeLeft = Math.min(100, (orangeWarn / tsmcScale) * 100);

  const breakdownHtml = Array.isArray(tsmc.breakdown) && tsmc.breakdown.length
    ? tsmc.breakdown.map(b => `<span class="badge badge-grade-B" style="margin-right:6px; margin-top:4px;">${esc(b.ticker)} 權重${Number(b.holding_weight_pct || 0).toFixed(1)}% × 2330占比${Number(b.tsmc_weight_in_holding_pct || 0).toFixed(1)}% ＝ <strong>${Number(b.contribution_pct || 0).toFixed(1)}%</strong></span>`).join('')
    : '<span style="font-size:12.5px; color:#94a3b8;">目前無台積電穿透曝險部位</span>';

  const modeLbl = cfg.mode === 'v2_flexible_full' ? '彈性滿倉 v2 (v2_flexible_full)' : '舊版模式 (v1_legacy)';
  const regLabel = reg.label || '中性均衡';
  const regScore = reg.effective_regime_score != null ? Number(reg.effective_regime_score) : 0;
  const tw = reg.target_weights || { market_cap: 47.5, semi_core: 22.5, high_div: 30.0 };
  const f5Txt = shadow.foreign_5d_bil != null
    ? `${Number(shadow.foreign_5d_bil) >= 0 ? '+' : ''}${Number(shadow.foreign_5d_bil).toFixed(1)} 億（shadow ${shadow.shadow_score != null ? Number(shadow.shadow_score).toFixed(2) : 'N/A'}）`
    : '暫無近 5 日外資序列';
  const writeBadge = isLiveApi
    ? '<span class="badge badge-grade-A">本機 API・即時生效</span>'
    : (canWrite
      ? '<span class="badge badge-grade-A">☁️ Cloudflare Actions 排程更新</span>'
      : '<span class="badge badge-grade-C">唯讀模式（需本機 API 或雲端寫入權杖）</span>');

  const opt = (val, cur, lbl) => `<option value="${esc(val)}"${cur === val ? ' selected' : ''}>${esc(lbl)}</option>`;

  return `<div id="ppV2PolicyCard" class="pp-panel">
    <div class="pp-panel-head" style="margin-bottom:10px;">
      <div>
        <div class="pp-panel-title">彈性滿倉配置與風控設定（v2 Policy）</div>
        <div class="pp-panel-desc">當前模式：<strong>${esc(modeLbl)}</strong> ｜ 保留既有 2330（新增半導體優先 0052）｜ 變更將經過後端參數白名單與上下界護欄校驗</div>
      </div>
      ${writeBadge}
    </div>

    <div class="pp-grid-2" style="margin-bottom:12px;">
      <div class="pp-kpi-card" style="background:var(--bg-inset);">
        <div class="pp-kpi-label">當下 Regime 動態目標重心</div>
        <div class="pp-kpi-val" style="font-size:17px;">${esc(regLabel)}（${regScore >= 0 ? '+' : ''}${regScore.toFixed(2)}）</div>
        <div class="pp-kpi-sub" style="margin-top:6px;">
          市值 <strong>${Number(tw.market_cap || 47.5).toFixed(1)}%</strong> ｜ 半導體 <strong>${Number(tw.semi_core || 22.5).toFixed(1)}%</strong> ｜ 高股息 <strong>${Number(tw.high_div || 30.0).toFixed(1)}%</strong>
        </div>
        <div style="font-size:12px; color:#94a3b8; margin-top:6px;">
          BFI82U 外資 5 日：${esc(f5Txt)} ｜ <span class="badge badge-grade-B">Shadow 觀察（未參與實盤權重）</span>
        </div>
      </div>

      <div id="ppTsmcLookthroughBox" class="pp-kpi-card" style="background:var(--bg-inset);">
        <div class="pp-panel-head" style="margin-bottom:4px;">
          <div class="pp-kpi-label" style="margin-bottom:0;">穿透式台積電 (2330) 總曝險</div>
          <span class="badge ${tsmcLight.badgeCls}">${tsmcLight.icon} ${esc(tsmcLight.label)}</span>
        </div>
        <div class="pp-kpi-val" style="font-size:18px; color:${tsmcLight.color};">${tsmcPct.toFixed(1)}%</div>
        <div class="pp-alloc-track" style="position:relative; margin:8px 0 6px;">
          <div class="pp-alloc-fill" style="width:${tsmcW.toFixed(1)}%; background:${tsmcLight.color};"></div>
          <div style="position:absolute; top:-2px; bottom:-2px; left:${softLeft.toFixed(1)}%; width:2px; background:#fbbf24;" title="黃燈軟警戒線 ${softWarn.toFixed(1)}%"></div>
          <div style="position:absolute; top:-2px; bottom:-2px; left:${orangeLeft.toFixed(1)}%; width:2px; background:#fb923c;" title="橘燈建議覆核線 ${orangeWarn.toFixed(1)}%"></div>
        </div>
        <div style="font-size:11.5px; color:#94a3b8; margin-bottom:4px;">黃燈軟警戒 ${softWarn.toFixed(1)}% ｜ 橘燈覆核 ${orangeWarn.toFixed(1)}%（純警戒不強迫砍倉）</div>
        <div>${breakdownHtml}</div>
      </div>
    </div>

    <div id="ppPolicyForm">
      <div class="pp-form-grid">
        <div class="pp-field">
          <label for="ppPolBandProfile">彈性區間寬度 (band_profile)</label>
          <select id="ppPolBandProfile" ${canWrite ? '' : 'disabled'}>
            ${opt('narrow', cfg.band_profile, 'narrow（窄：40-55 / 15-30 / 22.5-37.5）')}
            ${opt('standard', cfg.band_profile, 'standard（標準：30-65 / 10-40 / 15-45）')}
            ${opt('wide', cfg.band_profile, 'wide（寬：25-70 / 5-45 / 10-55）')}
          </select>
        </div>
        <div class="pp-field">
          <label for="ppPolRegimeTilt">景氣傾斜模式 (regime_tilt)</label>
          <select id="ppPolRegimeTilt" ${canWrite ? '' : 'disabled'}>
            ${opt('auto', cfg.regime_tilt, 'auto（依量化 Regime 自動傾斜）')}
            ${opt('growth', cfg.regime_tilt, 'growth（偏多成長）')}
            ${opt('balanced', cfg.regime_tilt, 'balanced（中性均衡 47.5/22.5/30）')}
            ${opt('defensive', cfg.regime_tilt, 'defensive（防禦滿倉高息低波）')}
          </select>
        </div>
        <div class="pp-field">
          <label for="ppPolCooldown">主動換倉冷卻期（15–60 交易日）</label>
          <input id="ppPolCooldown" type="number" min="15" max="60" step="1" value="${esc(cfg.cooldown_trading_days)}" ${canWrite ? '' : 'disabled'} />
        </div>
        <div class="pp-field">
          <label for="ppPolMinTrade">最低換倉金額（30,000–120,000 元）</label>
          <input id="ppPolMinTrade" type="number" min="30000" max="120000" step="5000" value="${esc(cfg.min_trade_amount_twd)}" ${canWrite ? '' : 'disabled'} />
        </div>
        <div class="pp-field">
          <label for="ppPolMinDrift">最低分類偏離門檻（4.0–10.0%）</label>
          <input id="ppPolMinDrift" type="number" min="4" max="10" step="0.5" value="${esc(cfg.min_drift_pct)}" ${canWrite ? '' : 'disabled'} />
        </div>
        <div class="pp-field">
          <label for="ppPolDivThreshold">股息零股再投入門檻（1,500–5,000 元）</label>
          <input id="ppPolDivThreshold" type="number" min="1500" max="5000" step="500" value="${esc(cfg.dividend_reinvest_threshold_twd)}" ${canWrite ? '' : 'disabled'} />
        </div>
        <div class="pp-field">
          <label for="ppPolTsmcWarn">穿透 2330 黃燈軟警戒（40.0–55.0%）</label>
          <input id="ppPolTsmcWarn" type="number" min="40" max="55" step="0.5" value="${esc(cfg.tsmc_soft_warning_pct)}" ${canWrite ? '' : 'disabled'} />
        </div>
      </div>
      <div class="pp-panel-head" style="margin-bottom:0; margin-top:8px;">
        <span style="font-size:12.5px; color:#94a3b8;">高股息配置比例：00713 ${Math.round(Number((cfg.high_div_mix && cfg.high_div_mix['00713']) || 0.7) * 100)}% / 0056 ${Math.round(Number((cfg.high_div_mix && cfg.high_div_mix['0056']) || 0.3) * 100)}%｜絕不改動既有持倉與歷史紀錄</span>
        <button id="ppPolicySubmitBtn" type="button" class="btn" onclick="submitPaperPortfolioPolicy()" ${canWrite ? '' : 'disabled'}>套用設定</button>
      </div>
      <div id="ppPolicyStatus" style="display:none; margin-top:10px; padding:10px 12px; border-radius:8px; font-size:13.5px;"></div>
    </div>
  </div>`;
}

function collectPaperPortfolioPolicyForm() {
  const bandProfile = String(((document.getElementById('ppPolBandProfile') || {}).value || '')).trim();
  const regimeTilt = String(((document.getElementById('ppPolRegimeTilt') || {}).value || '')).trim();
  const cooldown = Number(((document.getElementById('ppPolCooldown') || {}).value || ''));
  const minTrade = Number(((document.getElementById('ppPolMinTrade') || {}).value || ''));
  const minDrift = Number(((document.getElementById('ppPolMinDrift') || {}).value || ''));
  const divThreshold = Number(((document.getElementById('ppPolDivThreshold') || {}).value || ''));
  const tsmcWarn = Number(((document.getElementById('ppPolTsmcWarn') || {}).value || ''));

  if (!['narrow', 'standard', 'wide'].includes(bandProfile)) {
    return { ok: false, error: 'band_profile 僅允許 narrow / standard / wide' };
  }
  if (!['auto', 'growth', 'balanced', 'defensive'].includes(regimeTilt)) {
    return { ok: false, error: 'regime_tilt 僅允許 auto / growth / balanced / defensive' };
  }
  if (!Number.isInteger(cooldown) || cooldown < 15 || cooldown > 60) {
    return { ok: false, error: '冷卻期須為 15 至 60 的整數交易日' };
  }
  if (!Number.isFinite(minTrade) || minTrade < 30000 || minTrade > 120000) {
    return { ok: false, error: '最低換倉金額須介於 NT$ 30,000 至 120,000' };
  }
  if (!Number.isFinite(minDrift) || minDrift < 4.0 || minDrift > 10.0) {
    return { ok: false, error: '最低分類偏離門檻須介於 4.0% 至 10.0%' };
  }
  if (!Number.isFinite(divThreshold) || divThreshold < 1500 || divThreshold > 5000) {
    return { ok: false, error: '股息再投入門檻須介於 NT$ 1,500 至 5,000' };
  }
  if (!Number.isFinite(tsmcWarn) || tsmcWarn < 40.0 || tsmcWarn > 55.0) {
    return { ok: false, error: '穿透 2330 黃燈軟警戒須介於 40.0% 至 55.0%' };
  }

  return {
    ok: true,
    payload: {
      band_profile: bandProfile,
      regime_tilt: regimeTilt,
      cooldown_trading_days: cooldown,
      min_trade_amount_twd: Math.round(minTrade),
      min_drift_pct: Math.round(minDrift * 100) / 100,
      dividend_reinvest_threshold_twd: Math.round(divThreshold),
      tsmc_soft_warning_pct: Math.round(tsmcWarn * 100) / 100,
    },
  };
}

async function submitPaperPortfolioPolicy() {
  const statusEl = document.getElementById('ppPolicyStatus');
  const btn = document.getElementById('ppPolicySubmitBtn');
  const setMsg = (ok, msg) => {
    if (!statusEl) return;
    statusEl.style.display = 'block';
    statusEl.style.background = ok ? 'rgba(16,185,129,0.14)' : 'rgba(244,63,94,0.14)';
    statusEl.style.border = ok ? '1px solid rgba(52,211,153,0.45)' : '1px solid rgba(251,113,133,0.45)';
    statusEl.style.color = ok ? '#6ee7b7' : '#fda4af';
    statusEl.textContent = msg;
  };

  const collected = collectPaperPortfolioPolicyForm();
  if (!collected.ok) {
    setMsg(false, '❌ 參數驗證失敗：' + collected.error);
    return;
  }

  if (btn) btn.disabled = true;
  try {
    const res = await apiPost('/api/paper_portfolio/policy', collected.payload);
    const data = await res.json();
    if (res.status === 202 || data.status === 'accepted') {
      const prevGen = (STATE && STATE.generated_at) || '';
      const prevPp = (STATE && STATE.paper_portfolio) || {};
      const prevUpdatedAt = String((prevPp.state && prevPp.state.updated_at) || '');
      const prevLogsLen = Array.isArray(prevPp.logs) ? prevPp.logs.length : 0;
      if (statusEl) {
        statusEl.style.display = 'block';
        statusEl.style.background = 'rgba(16,185,129,0.14)';
        statusEl.style.border = '1px solid rgba(52,211,153,0.45)';
        statusEl.style.color = '#6ee7b7';
        statusEl.innerHTML = `${esc(data.message || '已送出至 GitHub Actions 更新 v2 Policy 設定！')} 系統將於 10 秒後開始自動偵測刷新。 `
          + `<button type="button" class="btn btn-outline btn-sm" style="margin-left:8px;" onclick="reloadPaperPortfolioPage()">🔄 立即重整</button>`;
      }
      startCloudPortfolioSyncPoll(prevGen, prevUpdatedAt, prevLogsLen, 'ppPolicyStatus');
      return;
    }
    if (!res.ok || data.status !== 'ok') {
      setMsg(false, '❌ 更新失敗：' + (data.message || ('HTTP ' + res.status)));
      return;
    }
    if (data.dashboard) {
      STATE = data.dashboard;
    } else if (STATE && STATE.paper_portfolio) {
      if (data.policy) STATE.paper_portfolio.state.policy = data.policy;
      if (data.v2_config) STATE.paper_portfolio.v2_config = data.v2_config;
      if (data.risk_metrics) STATE.paper_portfolio.risk_metrics = data.risk_metrics;
      if (data.v2_diagnostics) STATE.paper_portfolio.v2_diagnostics = data.v2_diagnostics;
    }
    PP_ACTIVE_SUBTAB = 'OVERVIEW';
    if (typeof renderAll === 'function') renderAll();
    if (typeof setAppMode === 'function') setAppMode('PORT');
    const stBox = document.getElementById('ppPolicyStatus');
    if (stBox) {
      stBox.style.display = 'block';
      stBox.style.background = 'rgba(16,185,129,0.14)';
      stBox.style.border = '1px solid rgba(52,211,153,0.45)';
      stBox.style.color = '#6ee7b7';
      const cfg = (data.v2_config || collected.payload);
      stBox.textContent = `✅ 已套用 v2 Policy 設定（區間 ${cfg.band_profile}｜傾斜 ${cfg.regime_tilt}｜冷卻 ${cfg.cooldown_trading_days} 日｜換倉門檻 NT$ ${Number(cfg.min_trade_amount_twd).toLocaleString('zh-TW')}），並即時重算風控摘要！`;
    }
  } catch (err) {
    setMsg(false, '❌ 無法連線至伺服器：' + (err && err.message ? err.message : err));
  } finally {
    const b = document.getElementById('ppPolicySubmitBtn');
    const canWriteNow = (typeof API_MODE !== 'undefined' && API_MODE === 'live') || CLOUD_PORTFOLIO_WRITE;
    if (b) b.disabled = !canWriteNow;
  }
}

function loadPaperPortfolioIntoAnalyzer() {
  const _notify = (m, k) => (typeof notifyUser === 'function' ? notifyUser(m, k) : (typeof alert === 'function' && alert(m)));
  const pp = STATE && STATE.paper_portfolio;
  const st = pp && pp.state;
  const holdings = st && st.holdings ? Object.values(st.holdings) : [];
  if (!holdings.length) {
    _notify('目前模擬投組為「空手（100% 現金）」，尚無 ETF 持股可帶入穿透診斷器。', 'warn');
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
    _notify('目前模擬持股（如純個股部位）不在 ETF 清單內，無法帶入 ETF 穿透診斷器。', 'warn');
    return;
  }
  USER_PORTFOLIO = next;
  if (typeof setAppMode === 'function') setAppMode('ETF');
  if (typeof switchEtfSubTab === 'function') switchEtfSubTab('CHARTS');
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
      const prevGen = (STATE && STATE.generated_at) || '';
      const prevPp = (STATE && STATE.paper_portfolio) || {};
      const prevUpdatedAt = String((prevPp.state && prevPp.state.updated_at) || '');
      const prevLogsLen = Array.isArray(prevPp.logs) ? prevPp.logs.length : 0;
      if (statusEl) {
        statusEl.style.display = 'block';
        statusEl.style.background = 'rgba(16,185,129,0.14)';
        statusEl.style.border = '1px solid rgba(52,211,153,0.45)';
        statusEl.style.color = '#6ee7b7';
        statusEl.innerHTML = `${esc(data.message || '已送出至 GitHub Actions 記帳排程！')} 系統將於 10 秒後開始自動偵測刷新。 `
          + `<button type="button" class="btn btn-outline btn-sm" style="margin-left:8px;" onclick="reloadPaperPortfolioPage()">🔄 立即重整</button>`;
      }
      startCloudPortfolioSyncPoll(prevGen, prevUpdatedAt, prevLogsLen);
      return;
    }
    if (!res.ok || data.status !== 'ok') {
      setMsg(false, '❌ 寫入失敗：' + (data.message || ('HTTP ' + res.status)));
      return;
    }
    PP_ACTIVE_SUBTAB = 'ORDER';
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

  const tradeLogs = logs.filter(r => {
    const a = String(r.action || '').toUpperCase();
    return a === 'BUY' || a === 'SELL';
  });
  const filteredLogs = logs.filter(r => {
    const a = String(r.action || '').toUpperCase();
    if (PP_LOG_FILTER === 'TRADES') return a === 'BUY' || a === 'SELL';
    if (PP_LOG_FILTER === 'HOLD') return a === 'HOLD';
    return true;
  });

  const tradeReasonsHtml = tradeLogs.length
    ? `<div class="pp-reason-list">${tradeLogs.slice(0, 20).map(r => {
        const act = String(r.action || '').toUpperCase();
        const isBuy = act === 'BUY';
        const reasonLbl = isBuy ? '買入理由' : '賣出理由';
        const isoDate = ppToIsoDate(r.date) || r.date;
        const gross = Number(r.gross_amount || 0);
        const costs = Number(r.fee || 0) + Number(r.tax || 0);
        return `<div class="pp-reason-item ${isBuy ? 'is-buy' : 'is-sell'}">
          <div class="pp-reason-head">
            <div class="pp-reason-meta">
              <strong style="color:var(--text-primary);">${esc(r.date)}</strong>
              ${ppActionBadge(act)}
              <span><strong>${esc(r.ticker)}</strong> ${esc(r.name && r.name !== '-' ? r.name : '')}</span>
              <span style="color:var(--text-secondary);">${Number(r.shares || 0).toLocaleString('zh-TW')} 股 @ ${Number(r.price || 0).toFixed(2)}（${ppFmtTwd(gross)}｜稅費 ${ppFmtTwd(costs)}）</span>
              <span class="badge badge-grade-B">${esc(ppSourceLabel(r.decision_source))}</span>
            </div>
            <button type="button" class="btn btn-outline btn-sm" onclick="selectPpTradeMarker('${esc(isoDate)}')">📍 看圖表點位</button>
          </div>
          <div class="pp-reason-text"><strong>${reasonLbl}：</strong>${esc(r.reason || '未填寫理由')}</div>
        </div>`;
      }).join('')}</div>`
    : `<div class="pp-status-line" style="margin-top:8px;">目前尚無實質買進／賣出紀錄，待排程或手動執行 BUY / SELL 後將在此列出每筆進出場理由。</div>`;

  const logRows = filteredLogs.length
    ? filteredLogs.slice(0, 30).map(r => `
      <tr>
        <td style="white-space:nowrap;">${esc(r.date)}</td>
        <td>${ppActionBadge(r.action)}</td>
        <td><strong>${esc(r.ticker)}</strong> ${r.name && r.name !== '-' ? esc(r.name) : ''}</td>
        <td style="text-align:right;">${Number(r.shares || 0) > 0 ? Number(r.shares).toLocaleString('zh-TW') : '—'}</td>
        <td style="text-align:right;">${Number(r.price || 0) > 0 ? Number(r.price).toFixed(2) : '—'}</td>
        <td style="text-align:right;">${Number(r.fee || 0) + Number(r.tax || 0) > 0 ? ppFmtTwd(Number(r.fee || 0) + Number(r.tax || 0)) : '—'}</td>
        <td style="text-align:right;">${ppFmtTwd(r.total_nav)} (${ppFmtPct(r.cum_return_pct)})</td>
        <td style="text-align:right;">${ppFmtTwd(r.benchmark_0050_nav)} (${ppFmtPct(r.benchmark_0050_return_pct)})</td>
        <td style="white-space:nowrap; font-size:12.5px;"><span class="badge badge-grade-B">${esc(ppSourceLabel(r.decision_source))}</span></td>
        <td style="min-width:220px; font-size:13px; color:#cbd5e1;">${esc(r.reason)}</td>
      </tr>`).join('')
    : `<tr><td colspan="10" style="text-align:center; color:#94a3b8; padding:16px;">目前篩選條件下無操作紀錄。</td></tr>`;

  const policy = st.policy || {};
  const excludedTxt = (policy.excluded_tickers || []).join('、') || '00406A、00400A、00631L';
  const coreTxt = coreList.join('、');
  const briefingContent = st.last_briefing_md
    ? `<pre class="pp-briefing-box" style="margin-top:10px;">${esc(st.last_briefing_md)}</pre>`
    : `<div class="pp-status-line" style="margin-top:10px;">尚未記錄盤後簡報，待第一次決策寫入後自動顯示於此。</div>`;

  const rm = pp.risk_metrics || {};
  const mddTxt = rm.portfolio_mdd_pct != null ? `${Number(rm.portfolio_mdd_pct).toFixed(2)}%` : '累積中';
  const bmddTxt = rm.benchmark_0050_mdd_pct != null ? `${Number(rm.benchmark_0050_mdd_pct).toFixed(2)}%` : '—';
  const sharpeTxt = rm.portfolio_sharpe != null ? Number(rm.portfolio_sharpe).toFixed(2) : `累積滿 5 日（${rm.sample_days || 0}/5）`;
  const volTxt = rm.portfolio_vol_pct != null ? `${Number(rm.portfolio_vol_pct).toFixed(1)}%` : '—';
  const maxWTxt = rm.max_weight_ticker ? `${esc(rm.max_weight_ticker)} (${Number(rm.max_weight_pct || 0).toFixed(1)}%)` : '空手 0%';
  const alertsHtml = Array.isArray(rm.rebalance_alerts) && rm.rebalance_alerts.length
    ? rm.rebalance_alerts.map(a => {
        const col = a.level === 'orange' ? '#fb923c' : (a.level === 'warn' ? '#f59e0b' : '#38bdf8');
        const txtCol = a.level === 'orange' ? '#fed7aa' : (a.level === 'warn' ? '#fcd34d' : '#bae6fd');
        return `<div class="pp-status-line" style="margin-top:8px; border-left:3px solid ${col}; color:${txtCol};">${esc(a.message)}</div>`;
      }).join('')
    : '<div class="pp-status-line" style="margin-top:8px; border-left:3px solid #10b981; color:#6ee7b7;">紀律護欄正常：三大類配置與穿透式 2330 曝險皆處安全區間，無急迫再平衡警示。</div>';

  box.innerHTML = `
    <div class="pp-banner">
      <div>
        <div class="pp-banner-title" style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <span>長天期台股模擬投資組合經理</span>
          ${ppActionBadge(st.last_action || 'HOLD')}
        </div>
        <div class="pp-banner-sub">
          帳本來源：<code>portfolio_state.json</code> ＋ <code>trade_log.csv</code>｜估值基準日：${esc(tot.as_of_date || '初始化中')}｜手續費 0.1425% × 6 折（低消 1 元）、證交稅 ETF 0.1% / 個股 0.3%
        </div>
      </div>
      <div class="pp-chart-controls">
        <button class="btn btn-outline btn-sm" onclick="exportPaperPortfolioCsv()">📥 匯出帳本 CSV</button>
        <button class="btn btn-outline btn-sm" onclick="loadPaperPortfolioIntoAnalyzer()">帶入 ETF 穿透診斷器</button>
      </div>
    </div>

    <div class="pp-kpi-grid">
      <div class="pp-kpi-card">
        <div class="pp-kpi-label">目前總資產淨值（本金 100 萬）</div>
        <div class="pp-kpi-val">${ppFmtTwd(nav)}</div>
        <div class="pp-kpi-sub">累積報酬：${ppFmtPct(tot.cum_return_pct)}</div>
      </div>
      <div class="pp-kpi-card">
        <div class="pp-kpi-label">同期買進並持有 0050（含息）</div>
        <div class="pp-kpi-val" style="color:var(--text-body);">${ppFmtTwd(bNav)}</div>
        <div class="pp-kpi-sub">0050 報酬：${ppFmtPct(bench.return_pct)} ｜ Alpha：${ppFmtPct(tot.alpha_vs_0050_pct)}</div>
      </div>
      <div class="pp-kpi-card">
        <div class="pp-kpi-label">可用現金（現金比重 ${cashPct.toFixed(1)}%）</div>
        <div class="pp-kpi-val" style="color:var(--accent-blue);">${ppFmtTwd(cash)}</div>
        <div class="pp-kpi-sub">待再投入高股息：${ppFmtTwd(st.pending_high_div_cash_twd || 0)}</div>
      </div>
      <div class="pp-kpi-card">
        <div class="pp-kpi-label">累積股息與交易成本</div>
        <div class="pp-kpi-val" style="color:var(--accent-light-green);">${ppFmtTwd(tot.total_dividends_twd || 0)}</div>
        <div class="pp-kpi-sub">手續費 ${ppFmtTwd(tot.total_fees_paid_twd || 0)} ｜ 證交稅 ${ppFmtTwd(tot.total_tax_paid_twd || 0)}</div>
      </div>
    </div>

    <nav class="subtab-bar" role="tablist" aria-label="模擬投組子分頁">
      <button id="ppSubTab_OVERVIEW" class="subtab-btn ${PP_ACTIVE_SUBTAB === 'OVERVIEW' ? 'active' : ''}" onclick="switchPpSubTab('OVERVIEW')">戰情與走勢圖</button>
      <button id="ppSubTab_LEDGER" class="subtab-btn ${PP_ACTIVE_SUBTAB === 'LEDGER' ? 'active' : ''}" onclick="switchPpSubTab('LEDGER')">持股與操作日誌<span class="st-badge">${logs.length}</span></button>
      <button id="ppSubTab_ORDER" class="subtab-btn ${PP_ACTIVE_SUBTAB === 'ORDER' ? 'active' : ''}" onclick="switchPpSubTab('ORDER')">手動記帳下單</button>
    </nav>

    <div id="ppSubPanel_OVERVIEW" class="subtab-panel ${PP_ACTIVE_SUBTAB === 'OVERVIEW' ? 'active' : ''}">
      <div id="ppRiskCard" class="pp-panel">
        <div class="pp-panel-head" style="margin-bottom:8px;">
          <div>
            <div class="pp-panel-title">風控指標與紀律護欄監控</div>
            <div class="pp-panel-desc">比較模擬投組與 0050 最大回撤、夏普值，並即時檢查單一持股集中度與股息再投入水位</div>
          </div>
          <span class="badge badge-grade-B">已累積 ${Number(rm.sample_days || 0)} 個淨值日</span>
        </div>
        <div class="pp-kpi-grid" style="margin-bottom:6px;">
          <div class="pp-kpi-card" style="background:var(--bg-inset);">
            <div class="pp-kpi-label">最大回撤 (MDD) vs 0050</div>
            <div class="pp-kpi-val" style="font-size:18px;">${mddTxt}</div>
            <div class="pp-kpi-sub">0050 基準回撤：${bmddTxt}</div>
          </div>
          <div class="pp-kpi-card" style="background:var(--bg-inset);">
            <div class="pp-kpi-label">年化夏普值 / 年化波動</div>
            <div class="pp-kpi-val" style="font-size:18px;">${sharpeTxt}</div>
            <div class="pp-kpi-sub">投組年化波動度：${volTxt}</div>
          </div>
          <div class="pp-kpi-card" style="background:var(--bg-inset);">
            <div class="pp-kpi-label">最大單一持股集中度</div>
            <div class="pp-kpi-val" style="font-size:18px;">${maxWTxt}</div>
            <div class="pp-kpi-sub">警戒門檻：35.0% ｜ 現金比重 ${cashPct.toFixed(1)}%</div>
          </div>
        </div>
        ${alertsHtml}
      </div>

      ${renderPpAllocationBars(st, pp)}

      ${renderPpV2PolicyPanel(st, pp, canWrite, isLiveApi)}

      <div id="ppMarketChartCard" class="pp-panel">
        <div class="pp-panel-head">
          <div>
            <div class="pp-panel-title">大盤走勢與模擬買賣點標記圖</div>
            <div class="pp-panel-desc">
              ▲ 買進（BUY）｜▼ 賣出（SELL）｜◆ 同日買賣調整｜點擊標記可檢視當日進出場價格與理由
            </div>
          </div>
          <div class="pp-chart-controls">
            <button type="button" class="pp-tab-btn ${PP_MARKET_CHART_SOURCE === 'TAIEX' ? 'active' : ''}" onclick="setPpMarketChartSource('TAIEX')">加權指數</button>
            <button type="button" class="pp-tab-btn ${PP_MARKET_CHART_SOURCE === '0050' ? 'active' : ''}" onclick="setPpMarketChartSource('0050')">0050</button>
            <span style="width:1px; height:18px; background:var(--border); margin:0 4px;"></span>
            <button type="button" class="pp-tab-btn ${PP_MARKET_CHART_RANGE === '1M' ? 'active' : ''}" onclick="setPpMarketChartRange('1M')">1月</button>
            <button type="button" class="pp-tab-btn ${PP_MARKET_CHART_RANGE === '3M' ? 'active' : ''}" onclick="setPpMarketChartRange('3M')">3月</button>
            <button type="button" class="pp-tab-btn ${PP_MARKET_CHART_RANGE === '1Y' ? 'active' : ''}" onclick="setPpMarketChartRange('1Y')">1年</button>
            <button type="button" class="pp-tab-btn ${PP_MARKET_CHART_RANGE === 'ALL' ? 'active' : ''}" onclick="setPpMarketChartRange('ALL')">全部</button>
          </div>
        </div>
        ${paperPortfolioMarketChart(pp)}
      </div>

      <div id="ppTradeReasonsCard" class="pp-panel">
        <div class="pp-panel-head" style="margin-bottom:8px;">
          <div>
            <div class="pp-panel-title">📋 每次買進／賣出交易理由紀錄</div>
            <div class="pp-panel-desc">完整保留每一筆實質 BUY / SELL 的成交條件、決策來源與進出場理由（最新在上）</div>
          </div>
          <span class="badge badge-grade-A">共 ${tradeLogs.length} 筆實質買賣</span>
        </div>
        ${tradeReasonsHtml}
      </div>

      <div id="ppCurveCard" class="pp-panel">
        <div class="pp-panel-title" style="margin-bottom:8px;">
          累積報酬率走勢對照（模擬投資組合 vs 買進持有 0050 含息再投入）
        </div>
        <div class="pp-panel-desc" style="margin-bottom:10px;">
          <span style="margin-right:16px;"><span style="display:inline-block; width:16px; height:3px; background:#10b981; vertical-align:middle; margin-right:4px;"></span>模擬投資組合</span>
          <span><span style="display:inline-block; width:16px; height:3px; background:#94a3b8; border-top:1px dashed #94a3b8; vertical-align:middle; margin-right:4px;"></span>買進持有 0050（含息再投入）</span>
        </div>
        ${paperPortfolioLineChart(pp.curve)}
      </div>

      <div id="ppBriefingCard" class="pp-panel">
        <div class="pp-panel-head">
          <div class="pp-panel-title">最新盤後模擬簡報與紀律護欄</div>
          <span class="badge badge-grade-A">最近決策日：${esc(st.last_decision_date || '尚未執行')}</span>
        </div>
        <div class="pp-panel-desc" style="color:var(--text-body); line-height:1.6;">
          <span><strong>核心標的池：</strong>${esc(coreTxt)}</span> ｜
          <span><strong>硬性排除：</strong>${esc(excludedTxt)}（及所有主動型 A 結尾 / Covered Call / 槓桿反向 ETF）</span>
        </div>
        ${briefingContent}
      </div>
    </div>

    <div id="ppSubPanel_LEDGER" class="subtab-panel ${PP_ACTIVE_SUBTAB === 'LEDGER' ? 'active' : ''}">
      <div id="ppHoldingsCard" class="pp-panel">
        <div class="pp-panel-title" style="margin-bottom:10px;">目前持股明細</div>
        <div class="pp-table-wrap">
          <table>
            <thead>
              <tr><th>代號</th><th>名稱</th><th>類別</th><th style="text-align:right;">股數</th><th style="text-align:right;">平均成本</th><th style="text-align:right;">最新收盤</th><th style="text-align:right;">市值</th><th style="text-align:right;">權重</th><th style="text-align:right;">未實現損益</th></tr>
            </thead>
            <tbody>${holdingsRows}</tbody>
          </table>
        </div>
      </div>

      <div id="ppLogCard" class="pp-panel">
        <div class="pp-panel-head" style="margin-bottom:10px;">
          <div class="pp-panel-title">每日操作與決策日誌（trade_log.csv 最近 30 筆）</div>
          <div class="pp-chart-controls">
            <button type="button" class="pp-tab-btn ${PP_LOG_FILTER === 'ALL' ? 'active' : ''}" onclick="setPpLogFilter('ALL')">全部 (${logs.length})</button>
            <button type="button" class="pp-tab-btn ${PP_LOG_FILTER === 'TRADES' ? 'active' : ''}" onclick="setPpLogFilter('TRADES')">僅看買賣 (${tradeLogs.length})</button>
            <button type="button" class="pp-tab-btn ${PP_LOG_FILTER === 'HOLD' ? 'active' : ''}" onclick="setPpLogFilter('HOLD')">僅看續抱 (${logs.length - tradeLogs.length})</button>
          </div>
        </div>
        <div class="pp-table-wrap">
          <table>
            <thead>
              <tr><th>日期</th><th>動作</th><th>標的</th><th style="text-align:right;">股數</th><th style="text-align:right;">成交價</th><th style="text-align:right;">手續費/稅</th><th style="text-align:right;">當日總資產</th><th style="text-align:right;">0050 基準</th><th>來源</th><th>決策理由（100 字內）</th></tr>
            </thead>
            <tbody>${logRows}</tbody>
          </table>
        </div>
      </div>
    </div>

    <div id="ppSubPanel_ORDER" class="subtab-panel ${PP_ACTIVE_SUBTAB === 'ORDER' ? 'active' : ''}">
      <div id="ppOrderCard" class="pp-panel">
        <div class="pp-panel-head">
          <div>
            <div class="pp-panel-title">網頁手動記帳（BUY / SELL / HOLD）</div>
            <div class="pp-panel-desc">寫入前皆會經過後端硬性風控護欄檢查（排除 00406A 等黑名單、不可買超現金、不可賣超庫存）。</div>
          </div>
          ${modeBadgeHtml}
        </div>
        ${modeCalloutHtml}
        <div class="pp-form-grid">
          <div class="pp-field"><label for="ppFormDate">交易日期</label>
            <input id="ppFormDate" type="date" value="${esc(tot.as_of_date || '')}" ${canWrite ? '' : 'disabled'} />
          </div>
          <div class="pp-field"><label for="ppFormAction">操作動作</label>
            <select id="ppFormAction" onchange="onPpActionChange()" ${canWrite ? '' : 'disabled'}>
              <option value="HOLD">HOLD（續抱觀望）</option>
              <option value="BUY">BUY（買進）</option>
              <option value="SELL">SELL（賣出）</option>
            </select>
          </div>
        </div>
        <div id="ppOrderInputsRow" class="pp-form-grid" style="opacity:0.45;">
          <div class="pp-field"><label for="ppFormTickerSelect">核心標的清單</label>
            <select id="ppFormTickerSelect" onchange="updatePpOrderPreview()" disabled>
              ${tickerOptions}
            </select>
          </div>
          <div class="pp-field"><label for="ppFormTickerCustom">或自訂代號（覆寫選單）</label>
            <input id="ppFormTickerCustom" type="text" placeholder="例如 2330 或 006208" oninput="updatePpOrderPreview()" disabled />
          </div>
          <div class="pp-field"><label for="ppFormShares">股數（正整數）</label>
            <input id="ppFormShares" type="number" min="1" step="1" value="1000" oninput="updatePpOrderPreview()" disabled />
          </div>
          <div class="pp-field"><label for="ppFormPrice">成交價（留空取官方收盤）</label>
            <input id="ppFormPrice" type="number" min="0.01" step="0.01" placeholder="自動帶入官方價" oninput="updatePpOrderPreview()" disabled />
          </div>
        </div>
        <div class="pp-field" style="margin-bottom:10px;">
          <label for="ppFormReason">決策理由（100 字以內，寫入 trade_log.csv）</label>
          <input id="ppFormReason" type="text" maxlength="100" placeholder="例如：美債殖利率回落，長天期分批加碼 0050 核心部位" ${canWrite ? '' : 'disabled'} />
        </div>
        <div id="ppOrderPreviewBox" class="pp-preview-box">
          預設動作 HOLD：不執行買賣，僅依最新收盤價結算總資產並寫入今日續抱紀錄。
        </div>
        <div class="pp-panel-head" style="margin-bottom:0;">
          <label style="font-size:13px; color:#cbd5e1; display:inline-flex; align-items:center; gap:6px; cursor:pointer;">
            <input id="ppFormForce" type="checkbox" ${canWrite ? '' : 'disabled'} />
            允許同日追加／覆寫決策紀錄（force）
          </label>
          <button id="ppFormSubmitBtn" class="btn" onclick="submitPaperPortfolioOrder()" ${canWrite ? '' : 'disabled'}>寫入模擬帳本</button>
        </div>
        <div id="ppFormStatus" style="display:none; margin-top:10px; padding:10px 12px; border-radius:8px; font-size:13.5px;"></div>
      </div>
    </div>`;
}
