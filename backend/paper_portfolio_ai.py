"""
雲端模擬投資組合經理執行器 (Cloud AI Portfolio Manager Runner — GitHub Models + 公開新聞 RSS)

免外部 AI 金鑰、零額外費用：
1. 在 GitHub Actions 中直接利用內建 GITHUB_TOKEN (需 permissions.models: read) 呼叫 GitHub Models
   (`https://models.github.ai/inference/chat/completions`)，無須 Gemini API 或信用卡。
2. 盤後自動抓取公開財經新聞 RSS（台股／台積電／三大法人；費半／美債殖利率／Fed），精簡打包後
   提供給模型進行「多方證據 vs 反方風險」雙視角評估。
3. 採「預設 HOLD、長天期自由判斷」紀律，並以模型備援鏈 (`openai/gpt-4.1` -> `openai/gpt-4o-mini`
   -> `openai/gpt-4o`) 處理限流；任何 API、解析或風控錯誤皆安全略過，不中斷主站同步。
"""
import html
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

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
    sync_data_json,
    validate_and_apply_decision,
)

from paper_portfolio_rules import evaluate_rule_based_decision, refresh_rule_briefing  # noqa: E402

GITHUB_MODELS_ENDPOINT = "https://models.github.ai/inference/chat/completions"
DEFAULT_MODEL_CHAIN = ("openai/gpt-4.1", "openai/gpt-4o-mini", "openai/gpt-4o")
RSS_FEEDS = (
    "https://news.google.com/rss/search?q=%E5%8F%B0%E8%82%A1+%E5%8F%B0%E7%A9%8D%E9%9B%BB+%E4%B8%89%E5%A4%A7%E6%B3%95%E4%BA%BA&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
    "https://news.google.com/rss/search?q=%E8%B2%BB%E5%9F%8E%E5%8D%8A%E5%B0%8E%E9%AB%94+%E7%BE%8E%E5%82%B5%E6%AE%96%E5%88%A9%E7%8E%87+Fed&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
)
_USER_AGENT = "twfin-research-bot/1.0"
_FALLBACK_HTTP_CODES = {404, 413, 429}


def parse_rss_headlines(xml_text, max_items=6):
    """從 RSS XML 解析標題與發佈時間，去除 HTML 與重複標題；格式錯誤時安全回傳空清單。"""
    if not xml_text or not str(xml_text).strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    out = []
    seen = set()
    for item in root.findall(".//item"):
        title_el = item.find("title")
        if title_el is None or not title_el.text:
            continue
        clean_title = re.sub(r"<[^>]+>", "", html.unescape(title_el.text))
        clean_title = " ".join(clean_title.split())
        if not clean_title or clean_title in seen:
            continue
        seen.add(clean_title)
        pub_el = item.find("pubDate")
        pub_str = " ".join((pub_el.text or "").split())[:32] if pub_el is not None and pub_el.text else ""
        out.append({"title": clean_title[:140], "pub_date": pub_str})
        if len(out) >= max_items:
            break
    return out


def fetch_financial_news_rss(feeds=RSS_FEEDS, timeout=10, max_total=12, opener=None):
    """擷取公開財經新聞 RSS 頭條；任一來源失敗僅記 warning 並略過。"""
    ctx = ssl.create_default_context()
    headlines = []
    seen = set()
    per_feed = max(1, (max_total + len(feeds) - 1) // max(1, len(feeds)))

    for url in feeds:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml"})
            if opener is not None:
                raw = opener(req, timeout)
            else:
                with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
            for item in parse_rss_headlines(raw, max_items=per_feed):
                if item["title"] not in seen:
                    seen.add(item["title"])
                    headlines.append(item)
                    if len(headlines) >= max_total:
                        return headlines
        except Exception as exc:  # noqa: BLE001 — 新聞抓取為輔助資訊，絕不中斷主流程
            logger.warning("財經新聞 RSS 取得失敗（已略過）：%s: %s", type(exc).__name__, exc)
    return headlines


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


def compact_brief_for_llm(brief, news_headlines=None):
    """精簡官方數據與新聞頭條，確保總 token 遠低於 GitHub Models 免費層單次上限。"""
    p = brief.get("portfolio") or {}
    holdings = [
        {
            "ticker": h.get("ticker"),
            "name": h.get("name"),
            "shares": h.get("shares"),
            "avg_cost": h.get("avg_cost"),
            "last_price": h.get("last_price"),
            "weight_pct": h.get("weight_pct"),
            "unrealized_pnl_pct": h.get("unrealized_pnl_pct"),
        }
        for h in (p.get("holdings") or [])
    ]
    assets = [
        {
            "ticker": a.get("ticker"),
            "name": a.get("name"),
            "close": a.get("close_price"),
            "chg_pct": a.get("change_pct"),
            "yield_pct": a.get("dividend_yield_pct"),
            "score_a": a.get("score_a"),
            "conc_a": a.get("conclusion_a"),
            "score_b": a.get("score_b"),
            "conc_b": a.get("conclusion_b"),
            "pe": a.get("pe_ratio"),
            "rev_yoy": a.get("rev_yoy_pct"),
        }
        for a in (brief.get("tracked_assets") or [])
    ]
    return {
        "as_of_date": brief.get("as_of_date"),
        "dividends_applied_today": brief.get("dividends_applied_today") or [],
        "account": {
            "cash_twd": p.get("cash_twd"),
            "pending_high_div_cash_twd": p.get("pending_high_div_cash_twd"),
            "totals": p.get("totals"),
            "benchmark_0050": {
                "nav_twd": (p.get("benchmark_0050") or {}).get("nav_twd"),
                "return_pct": (p.get("benchmark_0050") or {}).get("return_pct"),
                "last_price": (p.get("benchmark_0050") or {}).get("last_price"),
            },
            "holdings": holdings,
            "last_decision": {
                "date": p.get("last_decision_date"),
                "action": p.get("last_action"),
                "reason": p.get("last_reason"),
            },
        },
        "market_index": brief.get("market_index"),
        "institutional_flows_5d": (brief.get("institutional_flows_5d") or [])[:5],
        "tracked_assets": assets,
        "macro_highlights": brief.get("macro_highlights"),
        "v2_config": brief.get("v2_config") or (brief.get("policy") or {}).get("v2_config"),
        "v2_diagnostics": brief.get("v2_diagnostics"),
        "news_headlines": [n.get("title") for n in (news_headlines or []) if n.get("title")][:12],
    }


def build_manager_prompt(brief, news_headlines=None):
    """組裝給長天期模擬投資組合經理的雙視角自主決策提示詞。"""
    as_of = brief["as_of_date"]
    compact = compact_brief_for_llm(brief, news_headlines=news_headlines)
    rules = f"""
你是「長天期台股模擬投資組合經理」（不實際下單，僅維護模擬帳本）。請嚴守以下投資紀律並自主判斷：
1. 操作週期：以數季至數年長天期彈性滿倉輪動為主，避免頻繁短線進出。若未達再平衡條件或現金未達零股再投入門檻，請選擇 HOLD（orders 給 []），不要每天硬找理由交易。
2. 標的範圍：三大互斥分類為市值型核心（0050、006208）、半導體核心（0052 優先；既有 2330 保留不輕易賣出，可輔以 00891）及高股息防禦（00713、0056、00878、00919）。
3. 明確排除：嚴禁買進 Covered Call 主動型 ETF（如 00406A）、其他主動型 ETF（如 00400A）或槓桿/反向 ETF（如 00631L）。
4. 現金流與換股規則：可用現金（含除息）達 v2_config.dividend_reinvest_threshold_twd 即可以盤中零股投入最欠配分類至 100% 滿倉；防禦期改輪動至高息低波，不退回現金。
5. 帳務紀律：單筆或當日買進總額（含 0.1425% × 0.6 手續費）不可超過可用現金 cash_twd；賣出不可超過既有股數；股數須為正整數。
6. 雙視角獨立檢驗：先於內心對照「多方證據（基本面/營收/法人回補）」與「反方風險（美債殖利率/美股半導體 ETF SMH 波動/外資 BFI82U shadow 觀察/乖離與 2330 穿透集中風險）」，再做出獨立決策。

請**只輸出一個合法 JSON 物件**，不要加任何前後說明文字或 markdown：
{{
  "trade_date": "{as_of}",
  "action": "HOLD" | "BUY" | "SELL" | "REBALANCE",
  "orders": [
    {{"action": "BUY" | "SELL", "ticker": "0050", "shares": 1000}}
  ],
  "reason": "100 字以內的繁體中文決策理由（含多空依據）",
  "briefing_md": "完整盤後模擬簡報 Markdown（含：總資產與累積報酬率、與 0050 含息基準對照、今日操作與具體理由、後續觀察重點與風險提示）"
}}
""".strip()
    return f"{rules}\n\n【今日官方數據與財經新聞快照】\n{json.dumps(compact, ensure_ascii=False, indent=2)}"


def resolve_ai_token(api_key=None, env=None):
    """取得雲端 AI 權杖，優先順序：explicit -> GITHUB_MODELS_TOKEN -> GITHUB_TOKEN -> OPENAI_API_KEY。"""
    if api_key is not None:
        return str(api_key).strip()
    e = os.environ if env is None else env
    for name in ("GITHUB_MODELS_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY"):
        val = str(e.get(name) or "").strip()
        if val:
            return val
    return ""


def _resolve_model_chain(models=None):
    if models:
        return tuple(models)
    env_models = os.environ.get("TWFIN_AI_MODELS", "").strip()
    if env_models:
        parsed = [m.strip() for m in env_models.split(",") if m.strip()]
        if parsed:
            return tuple(parsed)
    return DEFAULT_MODEL_CHAIN


def has_external_llm_config(env=None):
    """僅在使用者明確設定外部相容 LLM 端點或金鑰時回傳 True（裸 GITHUB_TOKEN 因 GitHub Models 已停用而不啟用）。"""
    e = os.environ if env is None else env
    if str(e.get("GITHUB_MODELS_TOKEN") or "").strip():
        return True
    if str(e.get("OPENAI_API_KEY") or "").strip():
        return True
    if str(e.get("TWFIN_AI_BASE_URL") or "").strip() and resolve_ai_token(env=e):
        return True
    return False


def call_github_models_api(prompt, token, models=None, endpoint=None, timeout=60, opener=None):
    """
    呼叫 GitHub Models / OpenAI 相容端點，支援遇 429/404/413/5xx 自動切換備援模型。
    回傳 (response_text, used_model)。絕不在日誌印出 token。
    """
    url = (endpoint or os.environ.get("TWFIN_AI_BASE_URL") or GITHUB_MODELS_ENDPOINT).strip()
    chain = _resolve_model_chain(models)
    ctx = ssl.create_default_context()
    last_exc = None

    for idx, model_name in enumerate(chain):
        body = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": "你是謹慎、嚴守長天期紀律的台股模擬投資組合經理。只輸出合法 JSON 物件。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 1200,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        try:
            if opener is not None:
                raw = opener(req, timeout)
                status_code, content_type = 200, "application/json"
            else:
                with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                    status_code = getattr(resp, "status", 200)
                    content_type = resp.headers.get("Content-Type", "")
                    raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as je:
                snippet = repr((raw or "")[:80])
                raise ValueError(f"非 JSON 回應 (HTTP {status_code}, {content_type}): {snippet}") from je
            choices = data.get("choices") or []
            if not choices:
                raise ValueError(f"模型 {model_name} 未回傳 choices")
            msg = (choices[0].get("message") or {}).get("content") or ""
            if not str(msg).strip():
                raise ValueError(f"模型 {model_name} 回應內容為空")
            return str(msg).strip(), model_name
        except urllib.error.HTTPError as exc:
            last_exc = exc
            retryable = exc.code in _FALLBACK_HTTP_CODES or exc.code >= 500
            if retryable and idx + 1 < len(chain):
                logger.warning("GitHub Models %s 回傳 HTTP %s，切換備援模型 %s", model_name, exc.code, chain[idx + 1])
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            last_exc = exc
            if idx + 1 < len(chain):
                logger.warning("GitHub Models %s 失敗 (%s)，切換備援模型 %s", model_name, type(exc).__name__, chain[idx + 1])
                continue
            raise

    raise last_exc or RuntimeError("無可用的模型")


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
    news_fetcher=None,
):
    """
    執行每日雲端 AI 模擬投資組合經理。
    保證：無權杖、API 失敗、或決策違反風控護欄時，絕不中斷主站排程，也不寫入髒資料。
    """
    if os.environ.get("TWFIN_ENABLE_CLOUD_AI", "1").strip() == "0":
        mtm = mark_to_market_from_db(conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path)
        return {"status": "disabled", "as_of_date": mtm["snapshot"]["as_of_date"]}

    token = resolve_ai_token(api_key=api_key)
    if not token:
        mtm = mark_to_market_from_db(conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path)
        return {"status": "skipped_no_token", "as_of_date": mtm["snapshot"]["as_of_date"]}

    brief = prepare_brief_payload(
        conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path
    )
    if brief.get("already_decided_today"):
        return {"status": "already_decided", "as_of_date": brief["as_of_date"]}

    fetcher = news_fetcher or fetch_financial_news_rss
    caller = ai_caller or call_github_models_api
    try:
        headlines = fetcher()
        prompt = build_manager_prompt(brief, news_headlines=headlines)
        called = caller(prompt, token)
        if isinstance(called, tuple):
            raw_text, used_model = called[0], called[1]
        else:
            raw_text, used_model = called, "custom"

        decision = extract_json_object(raw_text)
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
        if state_path == DEFAULT_STATE_PATH:
            sync_data_json(state_path=state_path, log_path=log_path, data_json_path=data_json_path)
        briefing_md = new_state.get("last_briefing_md") or format_briefing_markdown(new_state)
        _write_step_summary(briefing_md)
        return {
            "status": "applied",
            "model": used_model,
            "news_count": len(headlines or []),
            "as_of_date": new_state["last_decision_date"],
            "action": new_state["last_action"],
            "total_nav_twd": new_state["totals"]["total_nav_twd"],
            "alpha_vs_0050_pct": new_state["totals"]["alpha_vs_0050_pct"],
            "rows_written": len(rows),
        }
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, PortfolioError, RuntimeError) as exc:
        logger.warning("雲端 AI 投資組合經理執行失敗（已安全略過，保留原帳本）：%s: %s", type(exc).__name__, exc)
        return {"status": "failed_safe", "error": f"{type(exc).__name__}: {exc}"}


def run_daily_portfolio_manager(
    conn=None,
    state_path=DEFAULT_STATE_PATH,
    log_path=DEFAULT_LOG_PATH,
    data_json_path=DEFAULT_DATA_JSON_PATH,
    api_key=None,
    ai_caller=None,
    news_fetcher=None,
):
    """
    執行每日雲端模擬投資組合經理（預設使用零金鑰確定性量化紀律引擎 `rule_engine_v1`）。
    若使用者明確設定外部 LLM（`OPENAI_API_KEY` / `GITHUB_MODELS_TOKEN` / `TWFIN_AI_BASE_URL`），
    則優先嘗試外部 AI，失敗時自動安全退回量化紀律引擎，確保每日決策不中斷且必附明確買賣理由。
    """
    if os.environ.get("TWFIN_ENABLE_CLOUD_AI", "1").strip() == "0":
        mtm = mark_to_market_from_db(conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path)
        return {"status": "disabled", "as_of_date": mtm["snapshot"]["as_of_date"]}

    brief = prepare_brief_payload(
        conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path
    )
    if brief.get("already_decided_today"):
        return {"status": "already_decided", "as_of_date": brief["as_of_date"]}

    fetcher = news_fetcher or fetch_financial_news_rss
    try:
        headlines = fetcher()
    except Exception as exc:  # noqa: BLE001
        logger.warning("新聞頭條抓取失敗（不影響量化決策）：%s: %s", type(exc).__name__, exc)
        headlines = []

    decision = None
    used_model = "rule_engine_v1"
    decision_source = "rule_cloud"

    should_try_llm = (ai_caller is not None) or has_external_llm_config()
    if should_try_llm:
        token = resolve_ai_token(api_key=api_key)
        if token or ai_caller is not None:
            caller = ai_caller or call_github_models_api
            try:
                prompt = build_manager_prompt(brief, news_headlines=headlines)
                called = caller(prompt, token)
                raw_text, llm_model = (called[0], called[1]) if isinstance(called, tuple) else (called, "custom")
                candidate = extract_json_object(raw_text)
                if not candidate.get("trade_date"):
                    candidate["trade_date"] = brief["as_of_date"]
                decision = candidate
                used_model = llm_model
                decision_source = "ai_cloud"
            except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
                logger.warning("外部 LLM 決策失敗，自動切換確定性量化紀律引擎：%s: %s", type(exc).__name__, exc)

    def _apply_decision(dec, model_name, src_name):
        res = mark_to_market_from_db(
            conn=conn, state_path=state_path, log_path=log_path, data_json_path=data_json_path
        )
        snap = res["snapshot"]
        new_state, rows = validate_and_apply_decision(
            res["state"],
            dec,
            prices_by_ticker=snap["prices"],
            names_by_ticker=snap["names"],
            leveraged_set=snap["leveraged_codes"],
            force=False,
            decision_source=src_name,
        )
        if src_name == "rule_cloud":
            new_state["last_briefing_md"] = refresh_rule_briefing(
                new_state, brief, dec, news_headlines=headlines
            )
        save_state(new_state, state_path)
        append_trade_logs(rows, log_path)
        if state_path == DEFAULT_STATE_PATH:
            sync_data_json(state_path=state_path, log_path=log_path, data_json_path=data_json_path)
        briefing_md = new_state.get("last_briefing_md") or format_briefing_markdown(new_state)
        _write_step_summary(briefing_md)
        trade_rows = [r for r in rows if r.get("action") in ("BUY", "SELL")]
        return {
            "status": "applied",
            "model": model_name,
            "decision_source": src_name,
            "news_count": len(headlines or []),
            "as_of_date": new_state["last_decision_date"],
            "action": new_state["last_action"],
            "orders_count": len(trade_rows),
            "reason": new_state.get("last_reason", ""),
            "total_nav_twd": new_state["totals"]["total_nav_twd"],
            "alpha_vs_0050_pct": new_state["totals"]["alpha_vs_0050_pct"],
            "rows_written": len(rows),
        }

    if decision is not None:
        try:
            return _apply_decision(decision, used_model, decision_source)
        except PortfolioError as exc:
            logger.warning("外部 LLM 決策未通過風控護欄 (%s)，改用確定性量化紀律引擎", exc)

    try:
        rule_dec = evaluate_rule_based_decision(brief, news_headlines=headlines)
        return _apply_decision(rule_dec, "rule_engine_v1", "rule_cloud")
    except (PortfolioError, ValueError, RuntimeError) as exc:
        logger.warning("量化紀律引擎執行失敗（已安全略過，保留原帳本）：%s: %s", type(exc).__name__, exc)
        return {"status": "failed_safe", "error": f"{type(exc).__name__}: {exc}"}


def main():
    res = run_daily_portfolio_manager()
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
