/* =========================================================================
   第五區視覺化圖表 1～7 渲染引擎（清楚標示時間範圍、單位與資料日期）
   ========================================================================= */
// 圖 1：台灣與美國 ETF 初級市場資金淨流向圖
function getLatestEtfLiveDate() {
  const etfs = (STATE && STATE.etf_center && STATE.etf_center.etfs) || [];
  const dates = etfs
    .map(e => (e.live && e.live.last_date) || e.trade_date || '')
    .map(d => String(d).slice(0, 10))
    .filter(d => /^\d{4}-\d{2}-\d{2}$/.test(d))
    .sort();
  if (dates.length) return dates[dates.length - 1];
  return STATE && STATE.generated_at ? String(STATE.generated_at).slice(0, 10) : '最新';
}

function updateEtfChartDateSubtitles() {
  if (typeof document === 'undefined') return;
  const d = getLatestEtfLiveDate();
  const s1 = document.getElementById('etfChart1Sub');
  if (s1) s1.textContent = `資料基準日：${d}（台股即時 / 美股種子）｜單位：台灣 ETF 為億元(TWD)、美國 ETF 為億美元(USD)｜嚴格區分初級申贖與次級成交量`;
  const s2 = document.getElementById('etfChart2Sub');
  if (s2) s2.textContent = `滿分 100 分｜綠色＝適合進一步研究｜橘色＝需注意單一持股集中風險｜藍色＝條件普通（台股即時基準：${d}）`;
  const s3 = document.getElementById('etfChart3Sub');
  if (s3) s3.textContent = `滿分 100 分｜綠色＝條件相對有利｜藍色＝持續觀察｜橘色＝等待更佳條件｜紅色＝風險偏高（台股即時基準：${d}）`;
  const s5 = document.getElementById('etfChart5Sub');
  if (s5) s5.textContent = `選擇任一檔 ETF，一眼看清底層單一個股集中度與產業權重結構（持股基本面資料基準：${d}）`;
  const s7 = document.getElementById('etfChart7Sub');
  if (s7) s7.textContent = `X 軸：年化波動度 (%) ｜ Y 軸：含息總報酬 (%) ｜ 氣泡大小：基金規模 ｜ 資料基準：${d}`;
}

function renderChart1Flows() {
  const box = document.getElementById('etfChart1FlowsBox');
  if (!box || !STATE || !STATE.etf_center) return;
  updateEtfChartDateSubtitles();
  const mkt = (document.getElementById('chart1MarketSwitch') || {}).value || 'ALL';
  let list = [...(STATE.etf_center.etfs || [])].filter(e => e.listing_market === 'TW' || e.listing_market === 'US');
  if (mkt !== 'ALL') list = list.filter(e => e.listing_market === mkt);
  // 沒有數字的 (台股 ETF 沒有官方初級市場申贖資料) 不畫成 0
  const noFlow = list.filter(e => e.primary_net_flow_value === null || e.primary_net_flow_value === undefined).length;
  list = list.filter(e => e.primary_net_flow_value !== null && e.primary_net_flow_value !== undefined);
  setSourceNote('etfChart1FlowsBox', 'etfChart1Note', noFlow ? `ℹ️ 有 ${noFlow} 檔 ETF 沒有初級市場申贖數字，未畫入（上市 ETF 的近 1 月淨申購由官方發行單位數的變化估算，要累積滿約一個月才有；上櫃 ETF 沒有官方來源）；圖上美股數字為手寫種子值，不會隨日排程變動。` : '');

  // 依絕對流量排序取前 12 檔代表
  list.sort((a, b) => Math.abs(b.primary_net_flow_value || 0) - Math.abs(a.primary_net_flow_value || 0));
  const top = list.slice(0, 12).sort((a, b) => (b.primary_net_flow_value || 0) - (a.primary_net_flow_value || 0));
  const maxAbs = Math.max(10, ...top.map(e => Math.abs(e.primary_net_flow_value || 0)));

  box.innerHTML = top.map(e => {
    const v = Number(e.primary_net_flow_value || 0);
    const pctW = Math.min(100, Math.max(4, (Math.abs(v) / maxAbs) * 100));
    const col = v >= 0 ? '#10b981' : '#f43f5e';
    return `
      <div class="etf-chart-bar-row" onclick="jumpToEtfCard('${e.etf_code}')">
        <div style="white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">
          <strong style="color:#f8fafc;">[${e.listing_market}] ${e.etf_code}</strong> <span style="color:#cbd5e1;">${e.etf_name}</span>
        </div>
        <div style="background:#090e1a; height:16px; border-radius:4px; overflow:hidden; display:flex; align-items:center;">
          <div style="width:${pctW.toFixed(1)}%; height:100%; background:${col}; border-radius:4px;"></div>
        </div>
        <div style="text-align:right; font-weight:800; color:${col};">
          ${v >= 0 ? '+' : ''}${v} <span style="font-size:12px; color:#94a3b8;">${e.aum_unit}</span>
        </div>
      </div>
    `;
  }).join('');
}

// 圖 2 & 圖 3：ETF 長期配置分數圖 (模型 A) vs 短中期市場動能圖 (模型 B)
function renderChart2And3Scores() {
  const boxA = document.getElementById('etfChart2LongScoreBox');
  const boxB = document.getElementById('etfChart3ShortScoreBox');
  if (!boxA || !boxB || !STATE || !STATE.etf_center) return;
  const all = STATE.etf_center.etfs || [];
  const nonLev = all.filter(e => e.is_leveraged_or_inverse === 0);
  const twOf = l => l.filter(e => e.listing_market !== 'US' && e.score_source === 'live');
  const usOf = l => l.filter(e => e.listing_market === 'US');
  const usIsLive = usOf(all).some(e => e.score_source === 'live');
  const usHeading = usIsLive ? '🇺🇸 美股（即時評分）' : '🇺🇸 美股（手寫評分，內建種子）';
  const top = (l, key, n) => [...l].sort((a, b) => (b[key] || 0) - (a[key] || 0)).slice(0, n);
  const heading = (t) => `<div style="font-size:13px; font-weight:800; color:#94a3b8; margin:10px 0 4px;">${t}</div>`;
  const rowsHtml = (list, key, colFn) => list.map((e, i) => {
    const s = Number(e[key] || 0);
    const col = colFn(e, s);
    return `
      <div class="etf-chart-bar-row" onclick="jumpToEtfCard('${esc(e.etf_code)}')">
        <div style="white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">
          <strong style="color:${col};">#${i + 1}</strong> <strong style="color:#f8fafc;">${esc(e.etf_code)}</strong> <span style="color:#cbd5e1;">${esc(e.etf_name)}</span>
        </div>
        <div style="background:#090e1a; height:16px; border-radius:4px; overflow:hidden;">
          <div style="width:${s}%; height:100%; background:${col};"></div>
        </div>
        <div style="text-align:right; font-weight:700; color:${col};">${s.toFixed(1)} 分</div>
      </div>`;
  }).join('');
  const colA = (e, s) => e.conclusion_a_long_term === '需注意集中風險' ? '#f59e0b' : (s >= 80 ? '#10b981' : '#38bdf8');
  const colB = (e, s) => e.is_leveraged_or_inverse ? '#f43f5e' : (e.conclusion_b_short_mid === '條件相對有利' ? '#10b981' : (e.conclusion_b_short_mid === '持續觀察' ? '#38bdf8' : (e.conclusion_b_short_mid === '等待更佳條件' ? '#f59e0b' : '#f43f5e')));
  const note = usIsLive
    ? '台股與美股分別依各自大盤基準與含稅成本公式即時評分，故分開呈現、各取前 8 名。'
    : '台股為官方行情即時公式評分、美股為手寫評分，尺度不同，因此分開排名、不互相比較。';
  boxA.innerHTML = `<div style="font-size:12.5px; color:var(--text-secondary);">${note}</div>`
    + heading('🇹🇼 台股（即時評分）') + rowsHtml(top(twOf(nonLev), 'total_score_a_long_term', 8), 'total_score_a_long_term', colA)
    + heading(usHeading) + rowsHtml(top(usOf(nonLev), 'total_score_a_long_term', 8), 'total_score_a_long_term', colA);
  boxB.innerHTML = `<div style="font-size:12.5px; color:var(--text-secondary);">${note}</div>`
    + heading('🇹🇼 台股（即時評分）') + rowsHtml(top(twOf(all), 'total_score_b_short_mid', 8), 'total_score_b_short_mid', colB)
    + heading(usHeading) + rowsHtml(top(usOf(all), 'total_score_b_short_mid', 8), 'total_score_b_short_mid', colB);
}

// 圖 4：台股 ETF 近一年實際價格走勢 (可切換 1Y / 3Y / 5Y；3Y、5Y 沒有官方實際走勢，會顯示說明而不畫曲線)
function switchPerfChartHorizon(h) {
  ETF_PERF_HORIZON = h;
  ['1Y', '3Y', '5Y'].forEach(k => {
    const b = document.getElementById('perfBtn_' + k);
    if (b) b.className = k === h ? 'btn btn-sm' : 'btn btn-outline btn-sm';
  });
  renderChart4PerfCurve();
}

function renderChart4PerfCurve() {
  const box = document.getElementById('etfChart4PerfCurveBox');
  if (!box || !STATE || !STATE.etf_center) return;
  const mkt = (document.getElementById('chart4MarketSwitch') || {}).value || 'TW';
  setSourceNote('etfChart4PerfCurveBox', 'etfChart4Note', 'ℹ️ 本圖僅繪製實際逐日收盤價走勢（價格報酬，不含息；起點 = 100）。未達 3 年／5 年逐日歷史區間僅顯示提示而不外推假曲線。');
  if (ETF_PERF_HORIZON !== '1Y') {
    box.innerHTML = '<div class="callout" style="--callout-col:var(--accent-orange);">逐日行情回補約 13～24 個月，沒有 3 年或 5 年的實際走勢，請切換回「近 1 年」。</div>';
    return;
  }
  const codes = mkt === 'US'
    ? ['VOO', 'QQQ', 'SMH', 'SCHD', 'TLT', 'GLD', 'VT', 'SOXL']
    : ['0050', '0052', '00713', '00878', '0056', '00919', '00937B', '00679B'];
  const colors = ['#10b981', '#f59e0b', '#38bdf8', '#a855f7', '#22d3ee', '#fb7185', '#84cc16', '#94a3b8'];
  const etfs = codes.map(c => (STATE.etf_center.etfs || []).find(x => x.etf_code === c))
    .filter(e => e && e.live && Array.isArray(e.live.curve) && e.live.curve.length >= 2);
  if (!etfs.length) {
    box.innerHTML = `<div class="callout" style="--callout-col:var(--accent-orange);">目前尚無足夠的${mkt === 'US' ? '美股' : '台股'}逐日行情可繪製走勢圖，請等待下次雲端同步後自動顯示。</div>`;
    return;
  }
  const t = d => new Date(d + 'T00:00:00Z').getTime();
  const series = etfs.map((e, idx) => {
    const c = e.live.curve, base = c[0][1];
    const pts = c.map(p => ({ t: t(p[0]), v: p[1] / base * 100 }));
    return { e, col: colors[idx % colors.length], pts, totalPct: pts[pts.length - 1].v - 100, start: c[0][0] };
  });
  const t0 = Math.min(...series.map(s => s.pts[0].t)), t1 = Math.max(...series.map(s => s.pts[s.pts.length - 1].t));
  const allVals = series.flatMap(s => s.pts.map(p => p.v));
  const minV = Math.min(90, ...allVals), maxV = Math.max(110, ...allVals);
  const span = Math.max(10, maxV - minV);
  const W = 680, H = 260, padL = 48, padR = 24, padT = 20, padB = 34;
  const X = tt => padL + (t1 === t0 ? 0 : (tt - t0) / (t1 - t0)) * (W - padL - padR);
  const Y = v => H - padB - ((v - minV) / span) * (H - padT - padB);

  const linesSvg = series.map(s => {
    const coords = s.pts.map(p => `${X(p.t).toFixed(1)},${Y(p.v).toFixed(1)}`);
    const [lx, ly] = coords[coords.length - 1].split(',');
    return `<polyline fill="none" stroke="${s.col}" stroke-width="2.4" points="${coords.join(' ')}" /><circle cx="${lx}" cy="${ly}" r="4" fill="${s.col}" />`;
  }).join('');
  const ticks = [0, 0.25, 0.5, 0.75, 1].map(f => t0 + (t1 - t0) * f);
  const xAxisSvg = ticks.map(tt => {
    const d = new Date(tt);
    return `<text x="${X(tt).toFixed(1)}" y="${H - 10}" fill="#94a3b8" font-size="12" text-anchor="middle">${d.getUTCFullYear()}/${String(d.getUTCMonth() + 1).padStart(2, '0')}</text>`;
  }).join('');
  const yTicks = [minV, minV + span * 0.5, maxV].map(v => `
      <line x1="${padL}" y1="${Y(v).toFixed(1)}" x2="${W - padR}" y2="${Y(v).toFixed(1)}" stroke="#1e293b" stroke-dasharray="4 4" />
      <text x="${padL - 8}" y="${(Y(v) + 4).toFixed(1)}" fill="#94a3b8" font-size="12" text-anchor="end">${v.toFixed(0)}</text>`).join('');
  const base100 = `<line x1="${padL}" y1="${Y(100).toFixed(1)}" x2="${W - padR}" y2="${Y(100).toFixed(1)}" stroke="#475569" stroke-width="1" />`;
  const legendHtml = [...series].sort((a, b) => b.totalPct - a.totalPct).map(s => `
    <span onclick="jumpToEtfCard('${esc(s.e.etf_code)}')" style="display:inline-flex; align-items:center; gap:6px; background:#090e1a; border:1px solid #1e293b; padding:4px 10px; border-radius:6px; font-size:13px; cursor:pointer;">
      <span style="width:12px; height:4px; background:${s.col}; display:inline-block;"></span>
      <strong style="color:#f8fafc;">${esc(s.e.etf_code)}</strong>
      <strong style="color:${s.totalPct >= 0 ? '#34d399' : '#fb7185'};">${s.totalPct >= 0 ? '+' : ''}${s.totalPct.toFixed(1)}%</strong>
      <span style="color:#94a3b8;">自 ${esc(s.start.slice(5))}</span>
    </span>`).join('');
  box.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:260px; background:#090e1a; border-radius:10px; border:1px solid #1e293b;" role="img" aria-label="台股 ETF 近一年價格走勢比較">
      ${yTicks}${base100}${linesSvg}${xAxisSvg}
    </svg>
    <div style="display:flex; flex-wrap:wrap; gap:8px; margin-top:12px;">${legendHtml}</div>`;
}

// 圖 5：ETF 底層前十大持股與產業配置視覺分布圖
function renderChart5HoldingsDist() {
  const box = document.getElementById('etfChart5HoldingsBox');
  const sel = document.getElementById('chart5EtfSelect');
  if (!box || !sel || !STATE || !STATE.etf_center) return;
  const code = sel.value || '0050';
  const e = (STATE.etf_center.etfs || []).find(x => x.etf_code === code) || STATE.etf_center.etfs[0];
  if (!e) return;

  const palette = ['#10b981', '#38bdf8', '#f59e0b', '#818cf8', '#f43f5e', '#94a3b8'];
  const secEntries = Object.entries(e.sector_weights || {});
  const secBar = secEntries.map(([sName, sPct], idx) => {
    const col = palette[idx % palette.length];
    return `<div class="stacked-bar-seg" style="width:${Math.max(4, sPct)}%; background:${col};">${sPct >= 10 ? `${sName} ${sPct}%` : ''}</div>`;
  }).join('');

  const holdsBars = (e.holdings || []).map(h => {
    const w = Math.min(100, Number(h.weight_pct || 0));
    const col = w >= 40 ? '#f59e0b' : '#38bdf8';
    return `
      <div class="etf-chart-bar-row">
        <div style="white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">
          <strong style="color:#f8fafc;">${h.constituent_code} ${h.constituent_name}</strong>
        </div>
        <div style="background:#090e1a; height:16px; border-radius:4px; overflow:hidden;">
          <div style="width:${w}%; height:100%; background:${col};"></div>
        </div>
        <div style="text-align:right; font-size:13.5px;">
          <strong style="color:#f8fafc;">${h.weight_pct}%</strong>
          ${h.live_rev_yoy !== null && h.live_rev_yoy !== undefined ? `<span style="color:#34d399; margin-left:4px;">+${h.live_rev_yoy.toFixed(0)}%</span>` : ''}
        </div>
      </div>
    `;
  }).join('');

  box.innerHTML = `
    <div style="font-size:14.5px; color:#cbd5e1; margin-bottom:8px;">
      <strong>${e.etf_code} ${e.etf_name}</strong> ｜ 前十大持股集中度：<strong style="color:#38bdf8;">${e.top10_concentration_pct}%</strong> ｜ 最大單一持股：<strong style="color:#fbbf24;">${e.max_single_holding_name}</strong>
    </div>
    <div class="stacked-bar-track" style="height:24px; margin-bottom:14px;">${secBar}</div>
    <div>${holdsBars}</div>
  `;
}

// 圖 7：ETF 風險與報酬比較散點圖 (Risk vs. Return SVG Scatter Plot)
function renderChart7RiskReturn() {
  const box = document.getElementById('etfChart7ScatterBox');
  if (!box || !STATE || !STATE.etf_center) return;
  const horizon = (document.getElementById('chart7HorizonSwitch') || {}).value || '1Y';
  const etfs = (STATE.etf_center.etfs || []).filter(e => {
    if (horizon === '3Y') return e.return_3y_ann_pct !== null && e.return_3y_ann_pct !== undefined;
    if (horizon === '5Y') return e.return_5y_ann_pct !== null && e.return_5y_ann_pct !== undefined;
    return true;
  });

  const missing = [];
  const pts = etfs.map(e => {
    let y = e.return_1y_total_pct;
    if (horizon === 'TWD1Y') y = e.twd_adjusted_1y_return_pct;
    else if (horizon === '3Y') y = e.return_3y_ann_pct;
    else if (horizon === '5Y') y = e.return_5y_ann_pct;
    let x = e.annualized_volatility_pct;
    if (y === null || y === undefined || x === null || x === undefined) { missing.push(e.etf_code); return null; }
    x = Number(x); y = Number(y);
    const col = e.is_leveraged_or_inverse ? '#f43f5e' : (e.conclusion_b_short_mid === '條件相對有利' ? '#10b981' : (e.conclusion_b_short_mid === '等待更佳條件' ? '#f59e0b' : '#38bdf8'));
    return { e, x, y, col };
  }).filter(Boolean);
  setSourceNote('etfChart7ScatterBox', 'etfChart7Note', missing.length ? `ℹ️ ${missing.length} 檔 ETF 沒有這個區間的含息報酬或波動度（台股 ETF 官方沒有含息報酬），未畫入：${missing.join('、')}。圖上美股的數字是手寫種子值。` : '');

  const minX = 0;
  const maxX = Math.max(35, ...pts.map(p => p.x)) * 1.08;
  const minY = Math.min(-5, ...pts.map(p => p.y)) - 4;
  const maxY = Math.max(35, ...pts.map(p => p.y)) + 6;
  const W = 680, H = 295, padL = 52, padR = 30, padT = 24, padB = 38;

  const toX = v => padL + ((v - minX) / (maxX - minX)) * (W - padL - padR);
  const toY = v => H - padB - ((v - minY) / (maxY - minY)) * (H - padT - padB);

  const zeroY = toY(0);
  const circlesSvg = pts.map(p => {
    const cx = toX(p.x).toFixed(1);
    const cy = toY(p.y).toFixed(1);
    return `
      <g style="cursor:pointer;" onclick="jumpToEtfCard('${p.e.etf_code}')">
        <circle cx="${cx}" cy="${cy}" r="7" fill="${p.col}" fill-opacity="0.85" stroke="#0f172a" stroke-width="1.5">
          <title>${p.e.etf_code} ${p.e.etf_name}｜年化波動度: ${p.x}%｜報酬率: ${p.y}%</title>
        </circle>
        <text x="${cx}" y="${(Number(cy) - 10).toFixed(1)}" fill="#f8fafc" font-size="11.5" font-weight="700" text-anchor="middle">${p.e.etf_code}</text>
      </g>
    `;
  }).join('');

  box.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:295px; background:#090e1a; border-radius:10px; border:1px solid #1e293b;">
      <line x1="${padL}" y1="${zeroY.toFixed(1)}" x2="${W - padR}" y2="${zeroY.toFixed(1)}" stroke="#334155" stroke-dasharray="4 4" />
      <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${H - padB}" stroke="#475569" />
      <line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}" stroke="#475569" />
      <text x="${W / 2}" y="${H - 8}" fill="#94a3b8" font-size="12.5" font-weight="700" text-anchor="middle">X 軸：年化波動度 Risk (%) ➔ 越往左波動越低</text>
      <text x="16" y="${H / 2}" fill="#94a3b8" font-size="12.5" font-weight="700" text-anchor="middle" transform="rotate(-90 16 ${H / 2})">Y 軸：含息報酬 Return (%)</text>
      ${circlesSvg}
    </svg>
    <div style="display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px; font-size:13.5px; color:#cbd5e1; margin-top:8px;">
      <span>🟢 綠色圓點：短中期條件相對有利 ｜ 🟠 橘色圓點：短期等待更佳條件 ｜ 🔴 紅色圓點：槓反或高風險標的</span>
      <span>💡 點擊圖上任一 ETF 代號即可跳轉至該卡片</span>
    </div>
  `;
}

