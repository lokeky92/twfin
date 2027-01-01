"""
資料來源健康度判定 (純函式，不依賴資料庫與網路，方便單元測試)。

狀態：
  OK        成功取得，筆數與資料日期都正常
  DEGRADED  成功取得，但筆數比前次少超過 50%（官方改版或回傳不完整的徵兆）
  STALE     成功取得，但資料日期已落後超過 STALE_BUSINESS_DAYS 個營業日
  FAILED    本次擷取失敗（沿用上一次的資料，不寫入假日期）
  EMPTY     擷取成功但沒有任何資料列

CRITICAL_SOURCES 失敗代表核心資料缺失，排程應整體失敗，避免把舊資料當成新資料發佈。
"""
import re
import sqlite3
import urllib.error
from datetime import date, datetime

STALE_BUSINESS_DAYS = 4
DROP_RATIO = 0.5

# source_key -> (顯示名稱, 資料日期是否每個營業日更新, 是否為關鍵來源)
CORE_SOURCES = {
    "twse_rev":  ("上市公司月營收 (MOPS t187ap05_L)", False, True),
    "tpex_rev":  ("上櫃公司月營收 (MOPS t187ap05_O)", False, True),
    "twse_pe":   ("上市本益比/股價淨值比 (BWIBBU_ALL)", True, False),
    "tpex_pe":   ("上櫃本益比/股價淨值比", True, False),
    "twse_t86":  ("上市三大法人個股買賣超 (T86)", True, False),
    "tpex_3i":   ("上櫃三大法人個股買賣超", True, False),
    "mi_index":  ("大盤與類股指數 (MI_INDEX)", True, False),
    "bfi82u":    ("三大法人買賣金額統計 (BFI82U)", True, False),
    "twse_quotes": ("上市個股每日收盤行情 (MI_INDEX ALLBUT0999)", True, False),
    "tpex_quotes": ("上櫃個股每日收盤行情", True, False),
}

# 非核心來源：單一來源異常時不阻斷主站資料匯出，但如實入庫供 CHK_SLA_01 與儀表板監控
# 注意：月報與週頻發布的 FRED H.10（DTWEXBGS / DEXTAUS）及落後 1~4 週的央行 BP01D01 設 daily=False，避免誤判 STALE
NON_CORE_SOURCES = {
    "twse_margin":         ("證交所信用交易融資餘額 (MI_MARGN)", True, False),
    "taifex_foreign_oi":   ("期交所外資臺股期貨未平倉 (TAIFEX)", True, False),
    "us_etf_twelvedata":   ("美股 13 檔 ETF 行情 (Twelve Data)", True, False),
    "macro_cbc_ef01m01":   ("央行 M1B/M2 年增率 (CBC EF01M01)", False, False),
    "macro_cbc_ef07m01":   ("央行外匯存底與 CPI (CBC EF07M01)", False, False),
    "macro_cbc_ef03m01":   ("央行外匯存款餘額 (CBC EF03M01)", False, False),
    "macro_cbc_efa4m01":   ("央行放款與投資年增率 (CBC EFA4M01)", False, False),
    "macro_cbc_eh45m01":   ("央行五大銀行購屋貸款 (CBC EH45m01)", False, False),
    "macro_cbc_bp01d01":   ("央行新台幣兌美元日匯率 (CBC BP01D01)", False, False),
    "macro_moea_orders":   ("經濟部外銷訂單 (MOEA)", False, False),
    "macro_ndc":           ("國發會景氣對策信號與五大行利率 (NDC)", False, False),
    "macro_mof_exports":   ("財政部海關出口統計 (MOF)", False, False),
    "macro_fred_dgs10":    ("FRED 美國 10 年期公債殖利率 (DGS10)", True, False),
    "macro_fred_dfedtaru": ("FRED 聯邦資金利率上限 (DFEDTARU)", True, False),
    "macro_fred_vixcls":   ("FRED VIX 恐慌指數 (VIXCLS)", True, False),
    "macro_fred_dtwexbgs": ("FRED 廣義美元指數 (DTWEXBGS)", False, False),
    "macro_fred_dextaus":  ("FRED H.10 新台幣兌美元匯率 (DEXTAUS)", False, False),
}

SOURCES = {**CORE_SOURCES, **NON_CORE_SOURCES}
CRITICAL_SOURCES = tuple(k for k, v in SOURCES.items() if v[2])

NON_CORE_SOURCE_IDS = {
    "twse_margin": "SRC_TWSE",
    "taifex_foreign_oi": "SRC_TWSE",
    "us_etf_twelvedata": "SRC_INTL_MKT",
    "macro_cbc_ef01m01": "SRC_CBC",
    "macro_cbc_ef07m01": "SRC_CBC",
    "macro_cbc_ef03m01": "SRC_CBC",
    "macro_cbc_efa4m01": "SRC_CBC",
    "macro_cbc_eh45m01": "SRC_CBC",
    "macro_cbc_bp01d01": "SRC_CBC",
    "macro_moea_orders": "SRC_MOEA",
    "macro_ndc": "SRC_NDC",
    "macro_mof_exports": "SRC_MOF",
    "macro_fred_dgs10": "SRC_FED_UST",
    "macro_fred_dfedtaru": "SRC_FED_UST",
    "macro_fred_vixcls": "SRC_FED_UST",
    "macro_fred_dtwexbgs": "SRC_FED_UST",
    "macro_fred_dextaus": "SRC_FED_UST",
}


def parse_date(value):
    """接受 'YYYYMMDD'、'YYYY-MM-DD'、民國 'YYYMMDD' (7 碼)；無法解析回傳 None。"""
    if value is None:
        return None
    s = str(value).strip().replace("-", "").replace("/", "")
    if not s.isdigit():
        return None
    try:
        if len(s) == 8:
            return datetime.strptime(s, "%Y%m%d").date()
        if len(s) == 7:
            return date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7]))
    except ValueError:
        return None
    return None


def business_days_between(start, end):
    """start (不含) 到 end (含) 之間的週一~週五天數；未考慮國定假日，所以門檻要寬鬆。"""
    if start is None or end is None or end <= start:
        return 0
    days = 0
    d = start
    while d < end:
        d = date.fromordinal(d.toordinal() + 1)
        if d.weekday() < 5:
            days += 1
    return days


def classify(ok, count, prev_count, data_date, today, daily=True):
    """回傳 (status, message)。"""
    if not ok:
        return "FAILED", "本次擷取失敗，沿用上一次的資料"
    if not count:
        return "EMPTY", "擷取成功但沒有任何資料列"
    if prev_count and count < prev_count * DROP_RATIO:
        return "DEGRADED", f"筆數 {count} 比前次 {prev_count} 少超過 {int(DROP_RATIO * 100)}%，可能是回傳不完整"
    if daily:
        d = parse_date(data_date)
        if d is not None and business_days_between(d, today) > STALE_BUSINESS_DAYS:
            return "STALE", f"資料日期 {d.isoformat()} 已落後 {business_days_between(d, today)} 個營業日"
    return "OK", "正常"


def critical_failures(statuses):
    """statuses: {source_key: status}。回傳需要讓排程失敗的來源清單。"""
    bad = ("FAILED", "EMPTY")
    return [k for k in CRITICAL_SOURCES if statuses.get(k) in bad or k not in statuses]


def age_status(data_date, today, daily=True):
    """依資料日期在『顯示當下』重新判斷是否過期 (靜態網站會比擷取時間更老)。"""
    if not daily:
        return None
    d = parse_date(data_date)
    if d is None:
        return None
    n = business_days_between(d, today)
    return "STALE" if n > STALE_BUSINESS_DAYS else "OK"


def minguo_ym_to_iso(data_ym):
    """'11510' -> '2026-10'；無法解析回傳原字串。"""
    s = str(data_ym or "").strip()
    if len(s) in (5, 6) and s.isdigit():
        return f"{int(s[:-2]) + 1911}-{s[-2:]}"
    return s


def extract_http_status(exc_or_text):
    """從例外物件或錯誤訊息擷取 HTTP 狀態碼（整數）；找不到回傳 None。"""
    if exc_or_text is None:
        return None
    if isinstance(exc_or_text, urllib.error.HTTPError):
        try:
            return int(exc_or_text.code)
        except (TypeError, ValueError):
            return None
    code_attr = getattr(exc_or_text, "status_code", None)
    if code_attr is not None:
        try:
            val = int(code_attr)
            if 100 <= val <= 599:
                return val
        except (TypeError, ValueError):
            pass
    m = re.search(r"\b(?:HTTP|API)\s+(\d{3})\b", str(exc_or_text))
    if m:
        val = int(m.group(1))
        if 100 <= val <= 599:
            return val
    return None


def _resolve_audit_source_id(cur, preferred):
    """確認 source_id 存在於 data_sources（避免最小測試 DB 觸發 FK 錯誤）。"""
    for cand in (preferred, "SRC_TWSE", "SRC_CBC"):
        if not cand:
            continue
        row = cur.execute("SELECT 1 FROM data_sources WHERE source_id = ?", (cand,)).fetchone()
        if row:
            return cand
    row = cur.execute("SELECT source_id FROM data_sources LIMIT 1").fetchone()
    return row[0] if row else None


def record_non_core_status(
    conn,
    source_key,
    outcome,
    *,
    data_date=None,
    record_count=0,
    http_status=None,
    message="",
    now_str=None,
    label=None,
    source_id=None,
    compliant_skip=False,
):
    """
    將非核心資料來源的執行結果寫入 data_source_status（嚴格遵守現有 CHECK 條件
    OK / DEGRADED / STALE / FAILED / EMPTY），並在 message 中結構化保留語意等級與 HTTP 狀態碼：
      - outcome='OK'      -> DB status='OK'       ('[OK] HTTP 200｜...')
      - outcome='SKIPPED' -> compliant_skip=True  (休市日／今日已同步) -> DB status='OK'       ('[SKIPPED] ...')
                          -> compliant_skip=False (未設定金鑰／停用抓取) -> DB status='DEGRADED' ('[SKIPPED] ...')
      - outcome='WARNING' -> DB status='DEGRADED' ('[WARNING] ...')
      - outcome='ERROR'   -> DB status='FAILED'   ('[ERROR] HTTP 403｜...')
    失敗或略過時自動保留前次有效的 record_count、data_date 與 last_success_at。
    """
    from common import now_iso

    norm = str(outcome or "ERROR").strip().upper()
    if norm not in ("OK", "WARNING", "ERROR", "SKIPPED"):
        norm = "ERROR"

    if norm == "OK":
        db_status = "OK"
    elif norm == "SKIPPED":
        db_status = "OK" if compliant_skip else "DEGRADED"
    elif norm == "WARNING":
        db_status = "DEGRADED"
    else:
        db_status = "FAILED"

    prefix = f"[{norm}]"
    if http_status is not None:
        prefix = f"{prefix} HTTP {int(http_status)}"
    detail = " ".join(str(message or "").split())
    full_msg = f"{prefix}｜{detail}" if detail else prefix
    full_msg = full_msg[:300]

    ts = now_str or now_iso()
    src_label = label or (SOURCES.get(source_key, (source_key, False, False))[0])

    try:
        cur = conn.cursor()
        prev = cur.execute("SELECT * FROM data_source_status WHERE source_key = ?", (source_key,)).fetchone()
    except sqlite3.OperationalError:
        return {
            "source_key": source_key,
            "outcome": norm,
            "db_status": db_status,
            "http_status": http_status,
            "message": full_msg,
        }

    prev_count = prev["record_count"] if prev else None
    keep_prev = norm in ("ERROR", "SKIPPED") or (norm == "WARNING" and not record_count)
    if keep_prev and prev:
        eff_count = prev["record_count"]
        eff_date = data_date or prev["data_date"]
        last_success = prev["last_success_at"]
    elif keep_prev:
        eff_count = int(record_count or 0)
        eff_date = data_date
        last_success = None
    else:
        eff_count = int(record_count or 0)
        eff_date = data_date or (prev["data_date"] if prev else None)
        last_success = ts

    cur.execute(
        """INSERT OR REPLACE INTO data_source_status
           (source_key, label, status, last_attempt_at, last_success_at, data_date, record_count, prev_record_count, message)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (source_key, src_label, db_status, ts, last_success, eff_date, eff_count or 0, prev_count, full_msg),
    )

    if db_status != "OK":
        audit_sid = _resolve_audit_source_id(cur, source_id or NON_CORE_SOURCE_IDS.get(source_key))
        if audit_sid:
            audit_st = "FAILED" if db_status in ("FAILED", "EMPTY") else "STALE_WARNING"
            try:
                cur.execute(
                    """INSERT INTO ingestion_audit_logs
                       (run_timestamp, task_name, source_id, status, records_affected, message)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (ts, f"LIVE_SRC_{source_key.upper()}", audit_sid, audit_st, eff_count or 0, f"{src_label}：{full_msg}"),
                )
            except sqlite3.Error:
                pass

    return {
        "source_key": source_key,
        "outcome": norm,
        "db_status": db_status,
        "http_status": http_status,
        "message": full_msg,
    }
