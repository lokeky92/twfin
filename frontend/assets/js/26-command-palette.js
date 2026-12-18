/* =========================================================================
   全域快捷搜尋面板（Ctrl+K / Cmd+K / 按 / 快速喚起）
   搜尋：系統分頁、台美 28 檔 ETF、1,989 家上市櫃公司（目前前 120 大+研究名單）、14 產業板塊
   ========================================================================= */

let CMD_PALETTE_OPEN = false;
let CMD_PALETTE_ITEMS = [];
let CMD_PALETTE_INDEX = 0;

function buildCommandPaletteCatalog() {
  const items = [
    { cat: '導覽', code: 'TAB 1', title: '動態經濟地圖', sub: '10 秒結論・資金桑基圖・19 產業熱度地圖', keys: 'map overview sankey 首頁', act: () => setAppMode('A') },
    { cat: '導覽', code: 'TAB 2', title: '研究分析：八大資金池', sub: '央行貨幣・銀行放款・AI 六問白話解析', keys: 'analysis pools 研究', act: () => { setAppMode('B'); if (typeof switchAnalysisSubTab === 'function') switchAnalysisSubTab('POOLS'); } },
    { cat: '導覽', code: 'TAB 3', title: '專業數據與模型治理', sub: '五維評分・1,989 家檢索・三大法人・回測', keys: 'pro data companies table 專業數據', act: () => setAppMode('C') },
    { cat: '導覽', code: 'ETF', title: 'ETF 研究清單（28 檔台美 ETF）', sub: '模型 A 長期配置 × 模型 B 短中期進場雙軌評分', keys: 'etf list 清單', act: () => { setAppMode('ETF'); if (typeof switchEtfSubTab === 'function') switchEtfSubTab('LIST'); } },
    { cat: '導覽', code: 'ETF', title: 'ETF 比較圖表與個人投組穿透診斷', sub: '持股重疊熱力圖・風險報酬散點圖・走勢曲線', keys: 'etf charts portfolio overlap 圖表 診斷', act: () => { setAppMode('ETF'); if (typeof switchEtfSubTab === 'function') switchEtfSubTab('CHARTS'); } },
    { cat: '導覽', code: 'AI', title: 'Argon AI 多代理研究團隊', sub: '6 位專業 Agent 獨立稽核、交叉辯論與提案管理', keys: 'argon ai multi agent 辯論', act: () => { setAppMode('ETF'); if (typeof switchEtfSubTab === 'function') switchEtfSubTab('AI'); } },
    { cat: '導覽', code: 'PORT', title: '模擬投組戰情室', sub: '大盤買賣點圖・MDD 與夏普值・0050 績效對照', keys: 'paper portfolio 模擬投組 戰情', act: () => { setAppMode('PORT'); if (typeof switchPpSubTab === 'function') switchPpSubTab('OVERVIEW'); } },
    { cat: '導覽', code: 'ORDER', title: '模擬投組手動記帳下單', sub: 'BUY / SELL / HOLD 硬性風控下單與自動更新', keys: 'buy sell hold order 記帳 下單', act: () => { setAppMode('PORT'); if (typeof switchPpSubTab === 'function') switchPpSubTab('ORDER'); } },
  ];

  if (typeof STATE === 'undefined' || !STATE) return items;

  ((STATE.etf_center && STATE.etf_center.etfs) || []).forEach(e => {
    const px = (e.live && e.live.last_close != null) ? e.live.last_close : e.close_price;
    const mkt = e.listing_market === 'US' ? '美股' : '台股';
    items.push({
      cat: 'ETF',
      code: e.etf_code,
      title: e.etf_name || e.etf_code,
      sub: `${mkt} ETF｜${px != null ? px : 'N/A'}｜A:${Number(e.total_score_a_long_term || 0).toFixed(0)} B:${Number(e.total_score_b_short_mid || 0).toFixed(0)}｜${e.conclusion_a_long_term || ''}`,
      keys: `${e.etf_code} ${e.etf_name || ''} ${mkt} ${e.asset_class || ''} ${(e.holdings || []).map(h => h.constituent_code + ' ' + h.constituent_name).join(' ')}`,
      act: () => {
        if (typeof setAppMode === 'function') setAppMode('ETF');
        if (typeof jumpToEtfCard === 'function') jumpToEtfCard(e.etf_code);
      },
    });
  });

  const seenComp = new Set();
  (STATE.live_top_companies || []).forEach(c => {
    if (!c.company_code || seenComp.has(c.company_code)) return;
    seenComp.add(c.company_code);
    items.push({
      cat: '公司',
      code: c.company_code,
      title: c.company_name || c.company_code,
      sub: `${c.market_type || ''} ${c.official_industry || ''}｜月營收 YoY ${c.rev_yoy_pct != null ? c.rev_yoy_pct + '%' : 'N/A'}｜PE ${c.pe_ratio != null ? c.pe_ratio : 'N/A'}`,
      keys: `${c.company_code} ${c.company_name || ''} ${c.official_industry || ''}`,
      act: () => {
        if (typeof setAppMode === 'function') setAppMode('C');
        if (typeof jumpToProTab === 'function') jumpToProTab('pro-companies');
        const box = typeof document !== 'undefined' && document.getElementById('liveCompanySearch');
        if (box) {
          box.value = c.company_code;
          if (typeof renderLiveTopCompanies === 'function') renderLiveTopCompanies();
          if (typeof box.scrollIntoView === 'function') box.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      },
    });
  });

  (STATE.industries || []).forEach(ind => {
    items.push({
      cat: '產業',
      code: String(ind.total_weighted_score != null ? Math.round(ind.total_weighted_score) + '分' : '未評'),
      title: ind.industry_name || ind.industry_id,
      sub: `${ind.major_category || ''}｜${ind.rotation_state || ''}｜代表：${(ind.representative_companies || []).slice(0, 3).join('、')}`,
      keys: `${ind.industry_id} ${ind.industry_name || ''} ${ind.major_category || ''} ${(ind.representative_companies || []).join(' ')}`,
      act: () => {
        if (typeof setAppMode === 'function') setAppMode('C');
        if (typeof jumpToProTab === 'function') jumpToProTab('pro-rotation');
      },
    });
  });

  return items;
}

function renderCommandPaletteResults() {
  if (typeof document === 'undefined') return;
  const listEl = document.getElementById('cmdPaletteResults');
  if (!listEl) return;
  if (!CMD_PALETTE_ITEMS.length) {
    listEl.innerHTML = '<div class="cmd-empty">找不到符合的標的、公司或分頁，試試輸入代號（如 0050、2330、SMH）或關鍵字。</div>';
    return;
  }
  const safeEsc = typeof esc === 'function' ? esc : (s) => String(s || '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  listEl.innerHTML = CMD_PALETTE_ITEMS.map((it, i) => `
    <button type="button" class="cmd-item ${i === CMD_PALETTE_INDEX ? 'active' : ''}" onclick="executeCommandItem(${i})">
      <span class="cmd-tag">${safeEsc(it.cat)}</span>
      <span class="cmd-code">${safeEsc(it.code)}</span>
      <span class="cmd-main">
        <span class="cmd-title">${safeEsc(it.title)}</span>
        <span class="cmd-sub">${safeEsc(it.sub)}</span>
      </span>
    </button>
  `).join('');
}

function onCommandSearchInput(query) {
  const q = String(query || '').trim().toLowerCase();
  const catalog = buildCommandPaletteCatalog();
  if (!q) {
    CMD_PALETTE_ITEMS = catalog.slice(0, 14);
  } else {
    const terms = q.split(/\s+/).filter(Boolean);
    const rankScore = (it) => {
      const code = String(it.code || '').toLowerCase();
      const title = String(it.title || '').toLowerCase();
      if (code === q) return 100;
      if (code.startsWith(q) || title.startsWith(q)) return 60;
      if (title.includes(q)) return 40;
      return 10;
    };
    CMD_PALETTE_ITEMS = catalog
      .filter(it => {
        const hay = `${it.code} ${it.title} ${it.sub} ${it.keys || ''}`.toLowerCase();
        return terms.every(t => hay.includes(t));
      })
      .sort((a, b) => rankScore(b) - rankScore(a))
      .slice(0, 20);
  }
  CMD_PALETTE_INDEX = 0;
  renderCommandPaletteResults();
}

function executeCommandItem(index) {
  const item = CMD_PALETTE_ITEMS[index];
  if (!item) return;
  closeCommandPalette();
  if (typeof item.act === 'function') item.act();
}

function openCommandPalette() {
  if (typeof document === 'undefined') return;
  const bd = document.getElementById('cmdPaletteBackdrop');
  const modal = document.getElementById('cmdPaletteModal');
  const inp = document.getElementById('cmdPaletteInput');
  if (!bd || !modal) return;
  CMD_PALETTE_OPEN = true;
  bd.classList.add('open');
  modal.classList.add('open');
  if (inp) {
    inp.value = '';
    onCommandSearchInput('');
    if (typeof inp.focus === 'function') setTimeout(() => inp.focus(), 10);
  } else {
    onCommandSearchInput('');
  }
}

function closeCommandPalette() {
  if (typeof document === 'undefined') return;
  const bd = document.getElementById('cmdPaletteBackdrop');
  const modal = document.getElementById('cmdPaletteModal');
  CMD_PALETTE_OPEN = false;
  if (bd) bd.classList.remove('open');
  if (modal) modal.classList.remove('open');
}

if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('keydown', (ev) => {
    const key = String(ev.key || '');
    const isMetaK = (ev.ctrlKey || ev.metaKey) && key.toLowerCase() === 'k';
    const tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toUpperCase() : '';
    const isTyping = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (ev.target && ev.target.isContentEditable);
    const isSlash = !ev.ctrlKey && !ev.metaKey && !ev.altKey && key === '/' && !isTyping;

    if (isMetaK || isSlash) {
      ev.preventDefault();
      if (CMD_PALETTE_OPEN) closeCommandPalette();
      else openCommandPalette();
      return;
    }
    if (!CMD_PALETTE_OPEN) return;
    if (key === 'Escape') {
      ev.preventDefault();
      closeCommandPalette();
    } else if (key === 'ArrowDown') {
      ev.preventDefault();
      if (CMD_PALETTE_ITEMS.length) {
        CMD_PALETTE_INDEX = (CMD_PALETTE_INDEX + 1) % CMD_PALETTE_ITEMS.length;
        renderCommandPaletteResults();
      }
    } else if (key === 'ArrowUp') {
      ev.preventDefault();
      if (CMD_PALETTE_ITEMS.length) {
        CMD_PALETTE_INDEX = (CMD_PALETTE_INDEX - 1 + CMD_PALETTE_ITEMS.length) % CMD_PALETTE_ITEMS.length;
        renderCommandPaletteResults();
      }
    } else if (key === 'Enter') {
      if (CMD_PALETTE_ITEMS.length) {
        ev.preventDefault();
        executeCommandItem(CMD_PALETTE_INDEX);
      }
    }
  });
}
