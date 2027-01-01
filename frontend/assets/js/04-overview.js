/* =========================================================================
   1. 渲染 10秒全局結論快覽列
   ========================================================================= */
function renderTenSecPulse() {
  const s = STATE.live_summary || { total_companies: 1989, total_rev_trillion: 6.8635, total_yoy_pct: 45.49 };
  // 靜態備援：只有拿不到 STATE.home_pulse 的舊快照才會用到 (內容為 2026-11-21 前後手寫，不會更新)
  const staticPulses = [
    {
      q: "Q1. 現在台灣整體資金是增加還是減少？",
      a: "🟢 總量充沛創高、但借貸利率微緊",
      sub: "銀行總存款 68.54 兆、股市交割池 4.70 兆雙創歷史新高；惟放款利率 2.254% 創17年高點",
      color: "#10b981",
      q6: [
        "台灣整體的「錢池」仍在快速變大：2026年9月國銀總存款達 68.54 兆元、企業外匯存款突破 10.06 兆元、散戶股市交割戶（證券劃撥存款）達 4.6981 兆元，三項全數改寫歷史新高。",
        "因為全球 AI 資料中心向台灣瘋狂採購晶片與伺服器（10月外銷訂單 1,238.2 億美元、年增 78.3% 創歷史新高），巨額外匯貨款持續流入台灣銀行體系。",
        "代表台灣民間與企業手頭現金極度充裕，但因為10月通膨(CPI 2.33%)連續6個月高於2%警戒線，央行維持房市信用管制，五大銀行新放款利率升至 2.254%，屬於「錢很多、但央行不准資金亂炒房」的結構。",
        "具備真實訂單與現金流的 AI 權值龍頭、受惠存放利差擴大的大型金控銀行。",
        "依賴低利槓桿的營建不動產業、缺乏獲利支撐卻靠融資炒作的高本益比題材股。",
        "11月24~25日央行即將公布之10月 M1B/M2 年增率，以及五大銀行放款利率是否持續攀升。"
      ]
    },
    {
      q: "Q2. 資金目前主要流向哪些地方？",
      a: "🌊 內資狂買0050與AI、企業借錢擴產",
      sub: "11月 0050 淨申購破 2,200 億創高；國銀企業放款年增 +9.79% 創近 28 年新高",
      color: "#38bdf8",
      q6: [
        "資金正從「定期儲蓄存款」與「房地產」兩大傳統池子流出，大舉湧入「台股市值型 ETF（如 0050）」「企業實質擴產資本支出」與「高評級債券 ETF（如 00937B）」。",
        "11月台股受美股費半重挫影響回檔時，台灣散戶與內資展現驚人「越跌越買」力道，單月申購 0050 衝破 2,200 億元；同時科技大廠為擴充 2 奈米與 AI 機櫃產能，向銀行借貸推升放款年增率至 9.79%。",
        "代表內資已成為台股最強大的下檔支撐主力，且資金不是只玩金融遊戲，而是真正投入廠房設備與產能擴張。",
        "台灣50權值核心股（台積電、鴻海、聯發科、廣達）、大型金控及投資等級債券市場。",
        "近期遭遇數百億贖回的主動式 ETF，以及除息後面臨貼息考驗的部分高股息 ETF 成分股。",
        "觀察證券劃撥存款是否守穩 4.6 兆元以上，以及 0050 每日申贖淨額是否維持正流入。"
      ]
    },
    {
      q: "Q3. 哪些產業正在明顯升溫？",
      a: "🔥 晶圓代工、AI機櫃、水冷散熱、金控",
      sub: `全市場 ${s.total_companies} 家10月營收 ${s.total_rev_trillion} 兆(+${s.total_yoy_pct}%)創歷史新高`,
      color: "#34d399",
      q6: [
        "半導體晶圓代工(#1, 88.4分)、AI伺服器機櫃與連接(#2, 85.0分)、水冷散熱(#3, 84.1分)、半導體設備與測試介面(#4, 80.8分)及大型金控(#5, 79.7分)位居資金與基本面最熱前五名。",
        "台積電10月營收 5,868.9 億(+59.7%)、鴻海 1.305 兆(+45.7%)、廣達 3,532.5 億(+104.0%)、奇鋐 221.0 億(+34.4%)、旺矽 22.3 億(+92.7%)、智邦 446.6 億(+91.2%)全面改寫歷史新高。",
        "代表 AI 基礎建設已從「炒作概念」進入「實質巨額營收與出貨兌現期」，而金控則受惠企業放款利差創 17 年新高與內資避險買盤。",
        "一線具備整機櫃交付能力的 AI 代工廠、2奈米/CoWoS供應鏈、水冷零組件與銀行型金控。",
        "無法切入一線 CSP 供應鏈的二線高估值電子股，在 11 月震盪中遭遇嚴格汰弱留強。",
        "12月10日前公布之11月上市櫃營收是否延續月增(MoM > 0)，以及季報毛利率是否受進口晶片成本上升壓抑。"
      ]
    },
    {
      q: "Q4. 哪些產業正在明顯降溫？",
      a: "🧊 營建不動產、傳統塑化與大宗鋼鐵",
      sub: "房市全年移轉面臨 26 萬棟保衛戰；塑化鋼鐵受中國產能過剩與高進口成本擠壓",
      color: "#fb7185",
      q6: [
        "營建與不動產代銷(47.1分, LEVEL R)以及鋼鐵、塑化、水泥與化工(43.0分, LEVEL R)處於資金撤退榜尾。",
        "央行第七波房市信用管制與銀行房貸排撥緊縮持續，雖然10月因新青安2.0末班車趕撥使五大銀行房貸回升至727.9億，但實質成屋買氣急凍；塑化與普鋼則受制於中國產能過剩與強勢美元。",
        "代表「買房抗通膨」與「單看低股價淨值比(Low P/B)抄底傳產」在當前環境下面臨極高的資金機會成本與價值陷阱。",
        "由房市與傳統原物料撤出的內資資金，正轉向科技權值 ETF 與高評級債券。",
        "高土建融槓桿建商、大宗泛用塑膠與普通鋼材廠商。",
        "六都每月建物買賣移轉棟數年增率是否連續3個月轉正，以及亞洲石化產品利差是否翻正。"
      ]
    },
    {
      q: "Q5. 有沒有值得提早關注的新興趨勢？",
      a: "🌱 800G網通交換器、AI ASIC測試介面",
      sub: "10月資通信外銷訂單年增 +107.2% 創高；智邦10月營收年增 +91.2%、旺矽 +92.7%",
      color: "#a855f7",
      q6: [
        "當市場焦點還在傳統 AI 概念股時，「800G 資料中心高速交換器（智邦 2345）」與「雲端巨頭自研 AI ASIC 晶片測試介面（旺矽 6223）」的10月實質營收年增率已飆上 91%~92%！",
        "四大雲端巨頭(CSP)除了採購通用 GPU，正全力擴大自研 AI ASIC 晶片並升級資料中心跨機櫃網路頻寬至 800G/1.6T，帶動測試探針卡與高階交換器需求爆發。",
        "這是典型的「基本面已經率先大爆發，且具備向矽光子 CPO 長線演進潛力」的第二波核心硬體趨勢。",
        "具備實質 800G 交換器出貨實績之網通龍頭(2345 智邦，目前 P/E 16.84x)、高階探針卡龍頭(6223 旺矽)與高速 AEC 線束(3665 貿聯-KY)。",
        "僅有遠期 CPO 題材、目前尚無實質營收與 EPS 貢獻卻享有 60~80 倍本益比的純概念股。",
        "觀察 800G 交換器出貨佔比與半導體設備測試廠季報中之「合約負債（預收款）」變化。"
      ]
    },
    {
      q: "Q6. 現在最大的經濟或市場風險是什麼？",
      a: "⚠️ 美債5%殖利率＋費半重挫引發外資提款",
      sub: "11/20費半單日重挫10.7%、外資11月賣超5,495億、期貨空單9.86萬口、融資8,343億創高",
      color: "#f59e0b",
      q6: [
        "台灣實體經濟與企業營收處於歷史最強水準，但「外部國際金融條件」在11月中旬急遽收緊：美國10年期公債殖利率一度升破 5.0% (4.97%~5.14%)，費城半導體指數於11/20單日崩跌 10.67%。",
        "美國10月通膨(CPI/PPI)黏性高於預期，聯準會官員釋出鷹派訊號，加上美國對 AI 監管與海外資料中心稅收政策雜音，引發外資在台股現貨大舉提款並布建近 10 萬口期貨空單避險。",
        "代表短期市場主要矛盾不在台灣企業基本面，而在「高折現率壓抑高本益比股估值」以及「台股歷史新高融資餘額(8,343億元)若遇急跌可能引發去槓桿多殺多」。",
        "低本益比且具高現金股息保護的大型金控(中信金 P/E 16.5x、殖利率 3.68%)、低 P/E 的一線 AI 組裝龍頭(鴻海 P/E 12.7x、廣達 P/E 10.28x)及長天期投等債 ETF。",
        "高本益比(P/E > 45x)、高融資使用率且外資持股鬆動的中小型題材股。",
        "1. 美國10年期公債殖利率是否跌回 4.7% 以下；2. 外資台指期淨空單是否由 9.86 萬口降至 7 萬口以下；3. 新台幣匯率 33.0 元整數關卡。"
      ]
    }
  ];

  // 正常情況：六張卡由後端用官方 OpenAPI 即時資料產生 (backend/live_pulse.py)，隨每次同步更新
  const live = STATE.home_pulse && Array.isArray(STATE.home_pulse.items) && STATE.home_pulse.items.length === 6 ? STATE.home_pulse : null;
  const pulses = live ? live.items : staticPulses;
  const grid = document.getElementById('tenSecPulseGrid');
  let note = document.getElementById('pulseLiveNote');
  if (!note) {
    note = document.createElement('div');
    note.id = 'pulseLiveNote';
    note.style.cssText = 'font-size:12.5px; margin:8px 2px 0; color:var(--text-muted);';
    grid.parentNode.insertBefore(note, grid.nextSibling);
  }
  note.textContent = live
    ? `✅ 以上六張卡由官方即時資料自動產生（三大法人資料至 ${live.flows_through || '—'}；資料基準 ${STATE.generated_at || ''}）。點開可看算法、數字與資料日期。`
    : '⚠️ 此快照沒有即時摘要，以下為 2026-11-21 前後手寫的靜態內容，不會隨資料更新。';

  grid.innerHTML = pulses.map((p, idx) => `
    <div class="pulse-pill" onclick="openPulseDrawer(${idx})">
      <div class="pulse-q-row">
        <span class="pulse-dot" style="background:${p.color};"></span>
        <div class="pulse-q">${p.q}</div>
      </div>
      <div class="pulse-a">${p.a}</div>
      <div class="pulse-sub">${p.sub}</div>
    </div>
  `).join('');
  window.__PULSE_DATA__ = pulses;
}

function openPulseDrawer(idx) {
  const p = window.__PULSE_DATA__[idx];
  const html = buildSixQuestionsHtml(p.q6[0], p.q6[1], p.q6[2], p.q6[3], p.q6[4], p.q6[5],
    p.basis || "資料來源：中央銀行(2026-09/10)、經濟部外銷訂單(2026-10)、公開資訊觀測站MOPS(1,989家10月營收)、臺灣證券交易所(2026-11-20)（靜態內容，不隨資料更新）");
  openDrawer('<span class="badge badge-lvl4">10秒全局結論解讀</span>', p.a, p.q, html);
}

/* =========================================================================
   2. 渲染八大台灣資金總覽卡片 (8 Macro & Asset Vital Cards)
   ========================================================================= */
function renderEightVitalCards() {
  setSourceNote('eightVitalCardsGrid', 'eightVitalSourceNote',
    '🟢 八大資金池卡片已改為自動讀取最新官方 API（TWSE / TPEx / MOPS / 央行 / 國發會 / 財政部 / 經濟部 / FRED）與公開日線數據；僅 GDP、國銀存放款總額與證券劃撥餘額等無免費即時來源的項目維持最新人工基準並標註期間。');
  const s = STATE.live_summary || { total_companies: 0, total_rev_trillion: null, total_yoy_pct: null };
  const macroList = Array.isArray(STATE.macro_latest) ? STATE.macro_latest : [];
  const macroSeries = STATE.macro_series || {};
  const macroByCode = {};
  macroList.forEach(m => { if (m && m.metric_code) macroByCode[m.metric_code] = m; });
  const getM = code => macroByCode[code] || null;
  const mVal = code => {
    const row = getM(code);
    const v = row ? Number(row.cleaned_value) : NaN;
    return Number.isFinite(v) ? v : null;
  };
  const mYoy = code => {
    const row = getM(code);
    const v = row && row.yoy_pct != null ? Number(row.yoy_pct) : NaN;
    return Number.isFinite(v) ? v : null;
  };
  const mPer = code => (getM(code) && getM(code).period_covered) || '';
  const mIsLive = code => String((getM(code) && getM(code).revision_version) || '').startsWith('live');
  const getSpark = (code, fallback) => {
    const arr = Array.isArray(macroSeries[code]) ? macroSeries[code] : [];
    const vals = arr.map(r => Number(r && r.cleaned_value)).filter(Number.isFinite).slice(-6);
    return vals.length >= 2 ? vals : fallback;
  };
  const fmtN = (v, d = 2) => (v == null || !Number.isFinite(Number(v)) ? 'N/A' : Number(v).toLocaleString('zh-TW', { minimumFractionDigits: d, maximumFractionDigits: d }));
  const fmtS = (v, d = 2, u = '') => (v == null || !Number.isFinite(Number(v)) ? 'N/A' : `${Number(v) > 0 ? '+' : ''}${Number(v).toFixed(d)}${u}`);

  const allFlows = Array.isArray(STATE.institutional_flows) ? STATE.institutional_flows : [];
  const dailyFlows = allFlows.filter(r => r && r.period_type === 'DAILY')
    .sort((a, b) => String(b.period_label || '').localeCompare(String(a.period_label || '')));
  const monthlyFlows = allFlows.filter(r => r && r.period_type === 'MONTHLY')
    .sort((a, b) => String(b.period_label || '').localeCompare(String(a.period_label || '')));
  const latestDaily = dailyFlows[0] || {};
  const latestMonthly = monthlyFlows[0] || {};
  const latestDate = String(latestDaily.period_label || '').slice(0, 10) || mPer('TW_TAIEX_INDEX') || '';
  const foreign5d = dailyFlows.slice(0, 5).reduce((acc, r) => acc + (Number(r.foreign_net_billion) || 0), 0);
  const foreignM = latestMonthly.foreign_net_billion != null ? Number(latestMonthly.foreign_net_billion) : null;
  const itcM = latestMonthly.itc_net_billion != null ? Number(latestMonthly.itc_net_billion) : null;
  const itc5d = dailyFlows.slice(0, 5).reduce((acc, r) => acc + (Number(r.itc_net_billion) || 0), 0);
  const futuresRow = dailyFlows.find(r => r.foreign_futures_oi_contracts != null);
  const futuresOi = futuresRow ? Number(futuresRow.foreign_futures_oi_contracts) : null;
  const marginRow = dailyFlows.find(r => r.margin_balance_billion != null);
  const marginBal = marginRow ? Number(marginRow.margin_balance_billion) : null;
  const foreignSpark = dailyFlows.slice(0, 6).reverse().map(r => Number(r.foreign_net_billion)).filter(Number.isFinite);
  const itcSpark = dailyFlows.slice(0, 6).reverse().map(r => Number(r.itc_net_billion)).filter(Number.isFinite);

  const etfs = ((STATE.etf_center && STATE.etf_center.etfs) || []);
  const twEtfs = etfs.filter(e => e.listing_market === 'TW');
  const twEtfAumB = twEtfs.reduce((acc, e) => acc + (Number(e.aum_value != null ? e.aum_value : e.aum_billion_local) || 0), 0);
  const bondEtfs = etfs.filter(e => e.asset_class === '債券' && ['00679B', '00937B', 'LQD', 'TLT', 'SGOV'].includes(e.etf_code));
  const bondYields = bondEtfs.map(e => Number((e.live && e.live.dividend_yield_pct != null) ? e.live.dividend_yield_pct : e.dividend_yield_pct)).filter(v => Number.isFinite(v) && v > 0);
  const avgBondYield = bondYields.length ? bondYields.reduce((a, b) => a + b, 0) / bondYields.length : null;

  const ndc = mVal('TW_NDC_SCORE');
  const ndcLight = ndc == null ? '—' : (ndc >= 38 ? '紅燈' : ndc >= 32 ? '黃紅燈' : ndc >= 23 ? '綠燈' : ndc >= 17 ? '黃藍燈' : '藍燈');
  const gdp = mVal('TW_GDP_YOY');
  const cpi = mVal('TW_CPI_YOY');
  const m1b = mVal('TW_M1B_YOY');
  const m2 = mVal('TW_M2_YOY');
  const spread = mVal('TW_M1B_M2_SPREAD');
  const domDep = mVal('TW_DOM_BANK_DEPOSITS');
  const domLoan = mVal('TW_DOM_BANK_LOANS');
  const loanYoy = mVal('TW_BANK_LOAN_INV_YOY');
  const newRate = mVal('TW_FIVE_BANK_NEW_RATE');
  const fxRes = mVal('TW_FX_RESERVES');
  const giro = mVal('TW_SEC_GIRO_BAL');
  const us10y = mVal('US_10Y_YIELD');
  const fedU = mVal('US_FED_RATE_UPPER');
  const usdBroad = mVal('INTL_USD_BROAD');
  const smhEtf = ((STATE.etf_center && STATE.etf_center.etfs) || []).find(e => e.etf_code === 'SMH');
  const smhLive = smhEtf && smhEtf.metrics_source === 'live' && smhEtf.close_price != null;
  const usdtwd = mVal('TW_USD_TWD');
  const mort = mVal('TW_FIVE_BANK_MORTGAGE');
  const expOrd = mVal('TW_EXPORT_ORDERS');
  const expOrdYoy = mYoy('TW_EXPORT_ORDERS');
  const customs = mVal('TW_CUSTOMS_EXPORTS');
  const customsYoy = mYoy('TW_CUSTOMS_EXPORTS');
  const mopsRev = mVal('TW_MOPS_TOTAL_REV') != null ? mVal('TW_MOPS_TOTAL_REV') : s.total_rev_trillion;
  const mopsYoy = mYoy('TW_MOPS_TOTAL_REV') != null ? mYoy('TW_MOPS_TOTAL_REV') : s.total_yoy_pct;

  const isForeignIn = (foreignM != null ? foreignM : foreign5d) >= 0;
  const isSpreadBull = spread != null && spread >= 0;
  const isUs10yHigh = us10y != null && us10y >= 4.5;

  const cards = [
    {
      title: "1. 台灣整體資金環境",
      tag: ndc != null && ndc >= 38 ? "景氣熱絡・信用微緊" : "溫和擴張・持續監控",
      tagBg: ndc != null && ndc >= 32 ? "rgba(16,185,129,0.2)" : "rgba(56,189,248,0.2)",
      tagColor: ndc != null && ndc >= 32 ? "#34d399" : "#38bdf8",
      mainNum: ndc != null ? `${ndc.toFixed(0)}分 ${ndcLight}` : "資料同步中",
      subNum: `GDP ${fmtS(gdp, 2, '%')} (${mPer('TW_GDP_YOY') || 'Q'}) ｜ CPI ${fmtN(cpi, 2)}%`,
      plain: `國發會最新景氣對策信號（${mPer('TW_NDC_SCORE') || '—'}）維持 ${ndc != null ? ndc.toFixed(0) + ' 分 ' + ndcLight : '—'}；CPI 年增率 ${fmtN(cpi, 2)}% 決定央行利率與信用管制節奏。`,
      obsType: mIsLive('TW_NDC_SCORE') ? "即時官方統計 (國發會/主計總處)" : "統計參考 (等級A)",
      period: `${mPer('TW_NDC_SCORE') || '—'} ｜ CPI ${mPer('TW_CPI_YOY') || '—'}`,
      spark: getSpark('TW_NDC_SCORE', [36, 38, 39, 40]),
      q6: [
        `國發會景氣對策信號最新期間（${mPer('TW_NDC_SCORE') || '—'}）為 ${ndc != null ? ndc.toFixed(0) + ' 分（' + ndcLight + '）' : 'N/A'}；實質 GDP 年增率（${mPer('TW_GDP_YOY') || '—'}）為 ${fmtS(gdp, 2, '%')}。`,
        `通膨 CPI 年增率（${mPer('TW_CPI_YOY') || '—'}）為 ${fmtN(cpi, 2)}%，搭配外銷訂單 ${expOrd != null ? fmtN(expOrd, 1) + ' 億美元' : 'N/A'}，呈現內需溫和、外銷強勁的景氣結構。`,
        `景氣燈號分數與 CPI 共同決定整體市場資金環境的寬鬆／緊縮邊界。`,
        `具備實質營收動能之半導體先進製程、AI 伺服器供應鏈與受惠利差之大型金控。`,
        `受高利率與信用管制壓抑的房地產與毛利無法轉嫁的傳統產業。`,
        `持續追蹤下月國發會景氣燈號是否守穩黃紅／紅燈區間，以及 CPI 是否回落至 2% 以下。`
      ]
    },
    {
      title: "2. 貨幣供給變化 (M1B / M2)",
      tag: isSpreadBull ? "M1B > M2 黃金交叉" : "M1B / M2 收斂觀察",
      tagBg: isSpreadBull ? "rgba(16,185,129,0.2)" : "rgba(56,189,248,0.2)",
      tagColor: isSpreadBull ? "#34d399" : "#38bdf8",
      mainNum: m2 != null ? `M2 ${fmtS(m2, 2, '%')}` : "資料同步中",
      subNum: `M1B ${fmtS(m1b, 2, '%')} ｜ 剪刀差 ${fmtS(spread, 2, '%')}`,
      plain: `央行最新（${mPer('TW_M2_YOY') || '—'}）M2 日平均年增率 ${fmtS(m2, 2, '%')}、M1B ${fmtS(m1b, 2, '%')}，觀察定存資金轉向活存交割戶的動能。`,
      obsType: mIsLive('TW_M2_YOY') ? "即時官方統計 (央行 EF01M01)" : "直接官方統計 (等級A)",
      period: `${mPer('TW_M2_YOY') || '—'} ｜ 中央銀行`,
      spark: getSpark('TW_M2_YOY', [6.8, 7.0, 7.1]),
      q6: [
        `央行最新貨幣總計數（${mPer('TW_M2_YOY') || '—'}）：M1B 年增率 ${fmtS(m1b, 2, '%')}、M2 年增率 ${fmtS(m2, 2, '%')}，兩者差距（M1B－M2）為 ${fmtS(spread, 2, '%')}。`,
        `出口貨款匯入推升 M2，台股交投與 ETF 申購則推動定存轉活存（M1B）。`,
        `M1B－M2 差值僅作為股市資金活水代理指標，不可直接等同於股市漲跌保證。`,
        `高流動性權值股與市值型 ETF 核心成分股。`,
        `缺乏基本面與成交量的冷門中小型股。`,
        `觀察下月央行公布之 M1B－M2 差值是否擴大轉正。`
      ]
    },
    {
      title: "3. 銀行存款與放款變化",
      tag: loanYoy != null && loanYoy >= 7 ? "企業放款強勁擴張" : "信用穩定擴張",
      tagBg: "rgba(16,185,129,0.2)", tagColor: "#34d399",
      mainNum: loanYoy != null ? `放款 ${fmtS(loanYoy, 2, '%')}` : "資料同步中",
      subNum: `總存款 ${domDep != null ? fmtN(domDep, 2) + '兆' : 'N/A'} ｜ 新利率 ${newRate != null ? fmtN(newRate, 3) + '%' : 'N/A'}`,
      plain: `全體貨幣機構放款與投資年增 ${fmtS(loanYoy, 2, '%')}（${mPer('TW_BANK_LOAN_INV_YOY') || '—'}），五大銀行新承做放款利率 ${newRate != null ? fmtN(newRate, 3) + '%' : 'N/A'}。`,
      obsType: mIsLive('TW_BANK_LOAN_INV_YOY') ? "即時官方統計 (央行月報)" : "直接官方統計 (等級A)",
      period: `${mPer('TW_BANK_LOAN_INV_YOY') || '—'} ｜ 總存款 ${mPer('TW_DOM_BANK_DEPOSITS') || '—'}`,
      spark: getSpark('TW_BANK_LOAN_INV_YOY', [8.8, 9.2, 9.7]),
      q6: [
        `全體貨幣機構放款與投資年增率 ${fmtS(loanYoy, 2, '%')}；國銀總存款 ${domDep != null ? fmtN(domDep, 2) + ' 兆元' : 'N/A'}、總放款 ${domLoan != null ? fmtN(domLoan, 2) + ' 兆元' : 'N/A'}（靜態基準）；五大銀行新承做放款利率 ${newRate != null ? fmtN(newRate, 3) + '%' : 'N/A'}。`,
        `企業擴產資本支出與 AI 供應鏈營運週轉金需求推升銀行放款動能。`,
        `放款量增價揚有助銀行核心存放利差（NIM）表現，同時代表企業具實質投資意願。`,
        `以企金與財富管理見長之大型金控銀行。`,
        `高負債比、低毛利之傳產與中小型建商將面臨利息成本壓力。`,
        `持續追蹤放款年增率與五大銀行新放款利率變化。`
      ]
    },
    {
      title: "4. 外資資金動向 (FINI)",
      tag: isForeignIn ? "外資淨買超回補" : "外資偏空調節",
      tagBg: isForeignIn ? "rgba(16,185,129,0.2)" : "rgba(244,63,94,0.22)",
      tagColor: isForeignIn ? "#34d399" : "#fb7185",
      mainNum: foreignM != null ? `月${foreignM >= 0 ? '買' : '賣'}超 ${fmtN(Math.abs(foreignM), 0)}億` : `5日${foreign5d >= 0 ? '買' : '賣'}超 ${fmtN(Math.abs(foreign5d), 0)}億`,
      subNum: `外匯存底 ${fxRes != null ? fmtN(fxRes, 0) + '億美元' : 'N/A'} ｜ 期貨 ${futuresOi != null ? (futuresOi > 0 ? '+' : '') + futuresOi.toLocaleString('zh-TW') + '口' : 'N/A'}`,
      plain: `最新近 5 個交易日外資現貨累計 ${fmtS(foreign5d, 1, ' 億元')}；新台幣 ${usdtwd != null ? fmtN(usdtwd, 3) : 'N/A'}、FRED 廣義美元(DTWEXBGS) ${usdBroad != null ? fmtN(usdBroad, 2) : 'N/A'}。`,
      obsType: "即時官方統計 (TWSE / TAIFEX / 央行 / FRED)",
      period: `${latestDate || '—'} ｜ 外匯存底 ${mPer('TW_FX_RESERVES') || '—'}`,
      spark: foreignSpark.length >= 2 ? foreignSpark : [0, 0],
      q6: [
        `截至 ${latestDate || '最新交易日'}，最新月累計外資現貨 ${fmtS(foreignM, 1, ' 億元')}、近 5 日 ${fmtS(foreign5d, 1, ' 億元')}；外資台指期未平倉淨口數 ${futuresOi != null ? futuresOi.toLocaleString('zh-TW') + ' 口' : 'N/A'}；外匯存底 ${fxRes != null ? fmtN(fxRes, 2) + ' 億美元' : 'N/A'}。`,
        `外資流向高度連動美債 10Y 殖利率（${us10y != null ? fmtN(us10y, 2) + '%' : 'N/A'}）、FRED 廣義美元指數 DTWEXBGS（${usdBroad != null ? fmtN(usdBroad, 2) : 'N/A'}）與美股半導體 ETF SMH（${smhLive ? '$' + fmtN(smhEtf.close_price, 2) : '資料待更新'}）。`,
        `【防重複計算】外資現貨買賣超與跨境淨匯出不可直接相加；未匯出前僅屬部位調整。`,
        `外資連續回補之大型半導體與 AI 權值股。`,
        `外資高持股比重且估值偏高之個股在利率急升時易受調節。`,
        `觀察外資期貨淨空單與新台幣匯率（${usdtwd != null ? fmtN(usdtwd, 3) : 'N/A'}）是否同步改善。`
      ]
    },
    {
      title: "5. 台股內資與 ETF 動能",
      tag: itc5d >= 0 ? "投信持續承接" : "投信短線調節",
      tagBg: itc5d >= 0 ? "rgba(16,185,129,0.2)" : "rgba(245,158,11,0.22)",
      tagColor: itc5d >= 0 ? "#34d399" : "#fbbf24",
      mainNum: giro != null ? `劃撥 ${fmtN(giro, 2)}兆` : (twEtfAumB > 0 ? `ETF規模 ${fmtN(twEtfAumB, 0)}億` : "資料同步中"),
      subNum: `月投信 ${fmtS(itcM, 0, '億')} ｜ 融資 ${marginBal != null ? fmtN(marginBal, 0) + '億' : 'N/A'}`,
      plain: `追蹤 ${twEtfs.length} 檔台股 ETF 總規模約 ${twEtfAumB > 0 ? fmtN(twEtfAumB, 0) + ' 億元' : 'N/A'}；近 5 日投信累計 ${fmtS(itc5d, 1, ' 億元')}。`,
      obsType: "即時官方統計 (TWSE / 投信資料)",
      period: `${latestDate || '—'} ｜ 劃撥餘額 ${mPer('TW_SEC_GIRO_BAL') || '基準'}`,
      spark: itcSpark.length >= 2 ? itcSpark : [0, 0],
      q6: [
        `證券劃撥存款餘額 ${giro != null ? fmtN(giro, 2) + ' 兆元' : 'N/A'}（靜態基準）；最新追蹤台股 ETF 總規模約 ${twEtfAumB > 0 ? fmtN(twEtfAumB, 0) + ' 億元' : 'N/A'}；最新月投信累計 ${fmtS(itcM, 1, ' 億元')}、近 5 日 ${fmtS(itc5d, 1, ' 億元')}；融資餘額 ${marginBal != null ? fmtN(marginBal, 1) + ' 億元' : 'N/A'}。`,
        `台灣民間超額儲蓄與定期定額 ETF 結構性買盤，在盤勢回檔時提供下檔承接力。`,
        `【防重複計算】劃撥扣款 → ETF 申購 → 投信買超為同一筆內資的三個環節，嚴禁相加。`,
        `市值型 ETF（0050 / 006208 / 0052）核心權值股與高息低波標的。`,
        `融資餘額處於高檔時，若大盤急跌須留意散戶槓桿斷頭風險。`,
        `持續追蹤融資餘額變化與投信連續買超動能。`
      ]
    },
    {
      title: "6. 債券市場資金動向",
      tag: isUs10yHigh ? "美債殖利率高檔鎖息" : "利率壓力趨緩",
      tagBg: "rgba(56,189,248,0.2)", tagColor: "#38bdf8",
      mainNum: us10y != null ? `美債10Y ${fmtN(us10y, 2)}%` : "資料同步中",
      subNum: `Fed 上限 ${fedU != null ? fmtN(fedU, 2) + '%' : 'N/A'} ｜ 債券ETF均息 ${avgBondYield != null ? fmtN(avgBondYield, 2) + '%' : 'N/A'}`,
      plain: `美國 10 年期公債殖利率最新（${mPer('US_10Y_YIELD') || '—'}）為 ${us10y != null ? fmtN(us10y, 2) + '%' : 'N/A'}，提供穩健資金高息鎖利與股債互補配置選項。`,
      obsType: mIsLive('US_10Y_YIELD') ? "即時官方統計 (FRED / ETF 行情)" : "參考數據",
      period: `${mPer('US_10Y_YIELD') || '—'} ｜ Fed ${mPer('US_FED_RATE_UPPER') || '—'}`,
      spark: getSpark('US_10Y_YIELD', [4.4, 4.6, 4.8, 5.0]),
      q6: [
        `美國 10 年期公債殖利率（${mPer('US_10Y_YIELD') || '—'}）為 ${us10y != null ? fmtN(us10y, 2) + '%' : 'N/A'}；Fed 聯邦資金利率上限為 ${fedU != null ? fmtN(fedU, 2) + '%' : 'N/A'}；追蹤核心債券 ETF（00679B / 00937B / LQD / TLT / SGOV）平均配息率 ${avgBondYield != null ? fmtN(avgBondYield, 2) + '%' : 'N/A'}。`,
        `無風險利率維持相對高檔時，一方面吸引固定收益配置需求，另一方面也壓抑高本益比成長股估值。`,
        `債券 ETF（境內募集海外債券）在國際收支帳計為對外證券投資流出，不可與境內債重複計算。`,
        `長天期投資等級債、短債現金替代（SGOV）與財富管理業務穩健的銀行。`,
        `高本益比無獲利支撐的題材股，以及長債部位龐大之壽險 OCI 帳面波動風險。`,
        `觀察美國 10 年期公債殖利率是否跌破 4.5% 關鍵舒緩水位。`
      ]
    },
    {
      title: "7. 房地產市場資金動向",
      tag: "管制延續・觀察交屋",
      tagBg: "rgba(245,158,11,0.22)", tagColor: "#fbbf24",
      mainNum: mort != null ? `新房貸 ${fmtN(mort, 1)}億` : "資料同步中",
      subNum: `新承做利率 ${newRate != null ? fmtN(newRate, 3) + '%' : 'N/A'}`,
      plain: `央行最新（${mPer('TW_FIVE_BANK_MORTGAGE') || '—'}）五大銀行新承做購屋貸款 ${mort != null ? fmtN(mort, 2) + ' 億元' : 'N/A'}，新放款利率 ${newRate != null ? fmtN(newRate, 3) + '%' : 'N/A'}。`,
      obsType: mIsLive('TW_FIVE_BANK_MORTGAGE') ? "即時官方統計 (中央銀行月報)" : "直接官方統計 (等級A)",
      period: `${mPer('TW_FIVE_BANK_MORTGAGE') || '—'} ｜ 中央銀行`,
      spark: getSpark('TW_FIVE_BANK_MORTGAGE', [650, 680, 710, 728]),
      q6: [
        `五大銀行最新（${mPer('TW_FIVE_BANK_MORTGAGE') || '—'}）新承做購屋貸款金額為 ${mort != null ? fmtN(mort, 2) + ' 億元' : 'N/A'}；五大銀行新承做放款平均利率為 ${newRate != null ? fmtN(newRate, 3) + '%' : 'N/A'}。`,
        `新增房貸撥款反映交屋排撥與政策性貸款進度，屬落後指標，與當月實質買氣需分開判讀。`,
        `若銀行房貸審查維持緊縮且利率處於相對高檔，部分民間增量資金可能持續轉向市值型 ETF 與固定收益商品。`,
        `現金流穩健之金融與受惠資金配置轉移的資產管理機構。`,
        `高槓桿推案建商、代銷與傳統建材族群。`,
        `追蹤央行選擇性信用管制與五大銀行新房貸金額及利率的後續變化。`
      ]
    },
    {
      title: "8. 企業實質投資與外銷訂單",
      tag: expOrdYoy != null && expOrdYoy >= 15 ? "出口與訂單強勁成長" : "外銷動能穩定",
      tagBg: "rgba(16,185,129,0.2)", tagColor: "#34d399",
      mainNum: expOrd != null ? `訂單 ${fmtN(expOrd, 0)}億美元` : "資料同步中",
      subNum: `年增 ${fmtS(expOrdYoy, 1, '%')} ｜ 月營收 ${mopsRev != null ? fmtN(mopsRev, 2) + '兆' : 'N/A'}(${fmtS(mopsYoy, 1, '%')})`,
      plain: `最新（${mPer('TW_EXPORT_ORDERS') || '—'}）外銷訂單 ${expOrd != null ? fmtN(expOrd, 1) + ' 億美元' : 'N/A'}、海關出口 ${customs != null ? fmtN(customs, 1) + ' 億美元' : 'N/A'}（${fmtS(customsYoy, 1, '%')}）。`,
      obsType: "即時官方統計 (MOEA / MOF / MOPS)",
      period: `${mPer('TW_EXPORT_ORDERS') || '—'} ｜ 出口 ${mPer('TW_CUSTOMS_EXPORTS') || '—'}`,
      spark: getSpark('TW_EXPORT_ORDERS', [900, 1000, 1100, 1200]),
      q6: [
        `經濟部外銷訂單（${mPer('TW_EXPORT_ORDERS') || '—'}）達 ${expOrd != null ? fmtN(expOrd, 1) + ' 億美元' : 'N/A'}（年增 ${fmtS(expOrdYoy, 1, '%')}）；財政部海關出口（${mPer('TW_CUSTOMS_EXPORTS') || '—'}）達 ${customs != null ? fmtN(customs, 1) + ' 億美元' : 'N/A'}（年增 ${fmtS(customsYoy, 1, '%')}）；全體上市櫃月營收（${s.total_companies || '—'} 家）合計 ${mopsRev != null ? fmtN(mopsRev, 2) + ' 兆元' : 'N/A'}（年增 ${fmtS(mopsYoy, 1, '%')}）。`,
        `AI 伺服器、先進製程晶片與高速網通需求是台灣外銷訂單與出口的核心引擎。`,
        `外銷訂單通常領先實際海關出口與公司月營收 1～3 個月，可用於驗證未來一季科技供應鏈出貨能見度。`,
        `晶圓代工、先進封裝設備、AI 伺服器組裝與散熱／網通領導廠商。`,
        `非 AI 傳統製造業與原物料成本上升壓力較大族群。`,
        `持續追蹤下月外銷訂單與上市櫃月營收年增率能否維持雙位數擴張。`
      ]
    }
  ];

  document.getElementById('eightVitalCardsGrid').innerHTML = cards.map((c, idx) => {
    const minV = Math.min(...c.spark);
    const maxV = Math.max(...c.spark);
    const range = (maxV - minV) || 1;
    const pts = c.spark.map((v, i) => {
      const x = (i / Math.max(1, c.spark.length - 1)) * 110;
      const y = 26 - ((v - minV) / range) * 22;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(' ');

    return `
      <div class="vital-card" onclick="openVitalCardDrawer(${idx})">
        <div class="vital-top">
          <span class="vital-label">${esc(c.title)}</span>
          <span class="vital-status-tag" style="background:${c.tagBg}; color:${c.tagColor};">${esc(c.tag)}</span>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:flex-end;">
          <div>
            <div class="vital-number">${esc(c.mainNum)}</div>
            <div style="font-size:12px; color:var(--accent-blue); font-weight:700;">${esc(c.subNum)}</div>
          </div>
          <svg width="115" height="30" style="overflow:visible;">
            <polyline fill="none" stroke="${c.tagColor}" stroke-width="2.5" points="${pts}" />
          </svg>
        </div>
        <div class="vital-plain">${esc(c.plain)}</div>
        <div class="vital-footer">
          <span>${esc(c.obsType)}</span>
          <span style="color:var(--accent-blue);">💬 AI白話六問 ➔</span>
        </div>
      </div>
    `;
  }).join('');
  window.__VITAL_CARDS__ = cards;
}

function openVitalCardDrawer(idx) {
  const c = window.__VITAL_CARDS__[idx];
  const html = buildSixQuestionsHtml(c.q6[0], c.q6[1], c.q6[2], c.q6[3], c.q6[4], c.q6[5],
    `統計口徑與性質：${c.obsType} ｜ 資料期間與來源：${c.period}`);
  openDrawer(`<span class="badge badge-grade-A">${c.obsType}</span>`, `${c.title}：${c.mainNum}`, c.subNum, html);
}

