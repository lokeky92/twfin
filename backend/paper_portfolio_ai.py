"""
雲端模擬投資組合經理執行器 (Cloud AI Portfolio Manager Runner)

於 GitHub Actions 盤後同步完成後呼叫（選用，需設定 GEMINI_API_KEY secret）：
1. 若未設定 GEMINI_API_KEY，僅確保帳本已完成除息與淨值對帳，安全略過 AI 決策。
2. 若今日（as_of_date）已有決策紀錄，直接略過避免重複下單。
3. 透過 Gemini REST API（啟用 Google Search grounding）讀取官方快照 + 查詢當日台股財經新聞、
   美股費半指數 (SOX) 與聯準會利率動態，依長天期紀律產出 JSON 決策，並經由
   paper_portfolio.validate_and_apply_decision() 硬性護欄驗證後落盤。
"""
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import logger  # noqa: E402
from paper_portfolio import (  # noqa: E402
    DEFAULT_DATA_JSON_PATH,
    DEFAULT_LOG_PATH,
    DEFAULT_STATE_PATH,
    PortfolioError,
    append_trade_logs,
    format_briefing_markdown,
    mark_to_market_from_db,
    prepare_brief_payload,
    save_state,
    validate_and_apply_decision,
)

DEFAULT_AI_MODEL = "gemini-2.5-flash"
GEMINI_ENDPOINT_TMPL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def extract_json_object(raw_text):
    """從模型文字中容錯擷取最外層 JSON 物件（支援去除 ```json ... ``` 圍欄）。"""
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("AI 回應內容為空")
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        return json.loads(fence.group(1))
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return json.loads(text[start : end + 1])
    return json.loads(text)


def build_manager_prompt(brief):
    """組裝給長天期模擬投資組合經理的完整決策提示詞。"""
    as_of = brief["as_of_date"]
    rules = """
你是「長天期台股模擬投資組合經理」（不實際下單，僅維護模擬帳本）。請嚴守以下投資策略與紀律：
1. 操作週期：以數季至數年長天期為主，避免頻繁短線進出。若無明確估值變化、分批建倉時點或再平衡需求，預設動作為 HOLD（續抱），不要每天硬找理由交易。
2. 標的範圍：以市值型 ETF（0050、006208、0052）、核心半導體權值股（2330 台積電）及高股息現金流標的（0056、00878、00919、00713）為主；可輔以 00891。
3. 明確排除：嚴禁買進具備上限風險或淨值易受侵蝕的 Covered Call 主動型 ETF（如 00406A）、其他主動型 ETF（如 00400A）或槓桿/反向 ETF（如 00631L）。
4. 現金流規則：高股息部位除息時已計入可用現金（見 pending_high_div_cash_twd），若該筆金額具規模，優先評估再投入市值型 ETF（0050 / 006208 / 0052）。
5. 帳務紀律：單筆或當日總買進金額（含 0.1425% × 0.6 手續費）不可超過可用現金 cash_twd；賣出不可超過既有股數；股數須為正整數（支援零股或整張 1000 股）。
6. 請先利用 Google Search 查詢今日（或最近交易日 {as_of}）台股重要財經新聞、美股費城半導體指數（SOX）最新走勢與美國聯準會（Fed）/ 美債利率動態，再結合下方官方資料庫快照做判斷。

請**只輸出一個合法 JSON 物件**，不要加任何前後說明文字，結構如下：
{{
  "trade_date": "{as_of}",
  "action": "HOLD" | "BUY" | "SELL" | "REBALANCE",
  "orders": [
    {{"action": "BUY" | "SELL", "ticker": "0050", "shares": 1000}}
  ],
  "reason": "100 字以內的繁體中文決策理由（含宏觀/費半或估值依據）",
  "briefing_md": "完整簡報（含：總資產與報酬率、與 0050 對照、今日操作與具體理由、後續觀察重點與風險提示）"
}}
若決策為 HOLD，orders 請給空陣列 []。
""".strip().format(as_of=as_of)

    snapshot_json = json.dumps(brief, ensure_ascii=False, indent=2)
    return f"{rules}\n\n【今日官方資料庫與模擬帳本快照】\n{snapshot_json}"


def call_gemini_api(prompt, api_key, model=None, timeout=60):
    """呼叫 Gemini REST API（含 Google Search grounding）並回傳模型文字。"""
    chosen = (model or os.environ.get("TWFIN_AI_MODEL") or DEFAULT_AI_MODEL).strip()
    url = GEMINI_ENDPOINT_TMPL.format(model=chosen)
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"temperature": 0.2},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        raise ValueError(f"Gemini API 未回傳 candidates：{data}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    texts = [p.get("text", "") for p in parts if p.get("text")]
    return "\n".join(texts).strip()


def _write_step_summary(markdown_text):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n" + markdown_text.strip() + "\n")
    except OSError as exc:
        logger.warning("寫入 GITHUB_STEP_SUMMARY 失敗：%s", exc)


def run_daily_ai_manager(
    conn=None,
    state_path=DEFAULT_STATE_PATH,
    log_path=DEFAULT_LOG_PATH,
    data_json_path=DEFAULT_DATA_JSON_PATH,
    api_key=None,
    ai_caller=None,
):
    """
    執行每日雲端 AI 模擬投資組合經理。
    保證：無金鑰、API 失敗、或決策違反風控護欄時，絕不中斷主站排程，也不寫入髒資料。
    """
    key = (api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    if not key:
        mtm = mark_to_market_from_db(
            conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path
        )
        return {"status": "skipped_no_api_key", "as_of_date": mtm["snapshot"]["as_of_date"]}

    brief = prepare_brief_payload(
        conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path
    )
    if brief.get("already_decided_today"):
        return {"status": "already_decided", "as_of_date": brief["as_of_date"]}

    caller = ai_caller or call_gemini_api
    try:
        prompt = build_manager_prompt(brief)
        raw_text = caller(prompt, key)
        decision = extract_json_object(raw_text)
        # 若 AI 漏填或填錯日期，統一對齊官方快照交易日
        if not decision.get("trade_date"):
            decision["trade_date"] = brief["as_of_date"]

        res = mark_to_market_from_db(
            conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path
        )
        snap = res["snapshot"]
        new_state, rows = validate_and_apply_decision(
            res["state"],
            decision,
            prices_by_ticker=snap["prices"],
            names_by_ticker=snap["names"],
            leveraged_set=snap["leveraged_codes"],
            force=False,
            decision_source="ai_cloud",
        )
        save_state(new_state, state_path)
        append_trade_logs(rows, log_path)
        briefing_md = new_state.get("last_briefing_md") or format_briefing_markdown(new_state)
        _write_step_summary(briefing_md)
        return {
            "status": "applied",
            "as_of_date": new_state["last_decision_date"],
            "action": new_state["last_action"],
            "total_nav_twd": new_state["totals"]["total_nav_twd"],
            "alpha_vs_0050_pct": new_state["totals"]["alpha_vs_0050_pct"],
            "rows_written": len(rows),
        }
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, PortfolioError) as exc:
        logger.warning("雲端 AI 投資組合經理執行失敗（已安全略過，保留原帳本）：%s: %s", type(exc).__name__, exc)
        return {"status": "failed_safe", "error": f"{type(exc).__name__}: {exc}"}


def main():
    res = run_daily_ai_manager()
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
