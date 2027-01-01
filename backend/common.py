"""
共用工具：台灣時區時間、具重試／退避／限速的官方 API JSON 擷取器。

所有後端模組應由此取得「現在時間」，避免在 UTC 主機 (GitHub Actions / Render / Docker)
上以 datetime.now() 加上 "+08:00" 字尾，造成時間戳整整差 8 小時。
"""
import gzip
import http.client
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

TW_TZ = timezone(timedelta(hours=8))

logger = logging.getLogger("twfin")
if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def now_tw():
    """目前的台灣時間 (aware datetime, UTC+8)。"""
    return datetime.now(TW_TZ)


def now_iso():
    """台灣時間 ISO 字串，例如 2026-11-23T20:00:00+08:00。"""
    return now_tw().strftime("%Y-%m-%dT%H:%M:%S+08:00")


def safe_float(val, default=None):
    """安全轉換為 float（去除千分位逗號與空白；None、無效字串或 NaN 回傳 default）。"""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        v = float(val)
        return default if v != v else v
    s = str(val).replace(",", "").strip()
    if s in ("", "-", "--", "N/A", "null", "None", "X0.00"):
        return default
    try:
        v = float(s)
        return default if v != v else v
    except (TypeError, ValueError):
        return default


def fmt_signed(val, nd=1, unit=""):
    """格式化帶正負號與千分位之數值字串；val 為 None 時回傳 'N/A'。"""
    return "N/A" if val is None else f"{val:+,.{nd}f}{unit}"


# ---------------------------------------------------------------------------
# HTTP 擷取：每個主機的最小請求間隔 + 指數退避重試
# ---------------------------------------------------------------------------
_SSL_CTX = ssl.create_default_context()
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TWFin-Research-Engine/1.0"

# 證交所 www.twse.com.tw 的 RWD JSON 端點官方建議每 3 秒最多 1 次，過快會被暫時封鎖 IP
HOST_MIN_INTERVAL_SEC = {
    "www.twse.com.tw": 3.0,
    "www.tpex.org.tw": 1.5,
}
DEFAULT_MIN_INTERVAL_SEC = 0.5

_rate_lock = threading.Lock()
_last_request_at = {}

# 斷路器：同一主機連續被對方斷線／拒絕 (疑似暫時封鎖 IP) 達到門檻後，本輪不再對它發請求。
# 被擋時繼續重試只會拉長封鎖；停手後保留舊資料、狀態欄標失敗，下一輪排程再試。
BLOCK_STREAK_LIMIT = 4
_block_streak = {}


class HostBlockedError(ConnectionError):
    """該主機本輪已被斷路器暫停，未實際發出請求。"""


def reset_host_blocks():
    with _rate_lock:
        _block_streak.clear()


def _looks_blocked(exc):
    """對方直接斷線、重設連線，或回 403／重新導向 (307/302 到封鎖頁) 視為疑似封鎖；逾時與 5xx 不算。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (302, 307, 403)
    return isinstance(exc, (ConnectionResetError, ConnectionAbortedError)) or         type(exc).__name__ == "RemoteDisconnected"


def _respect_rate_limit(host):
    interval = HOST_MIN_INTERVAL_SEC.get(host, DEFAULT_MIN_INTERVAL_SEC)
    with _rate_lock:
        last = _last_request_at.get(host)
        now = time.monotonic()
        if last is not None and now - last < interval:
            time.sleep(interval - (now - last))
        _last_request_at[host] = time.monotonic()


def _is_retryable(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
            ssl.SSLError,
            EOFError,
            gzip.BadGzipFile,
            zlib.error,
            json.JSONDecodeError,
        ),
    )


def describe_error(exc):
    """失敗原因的簡短描述 (給狀態欄用)：HTTP 狀態碼，或回應不是 JSON 時回應開頭幾個字 (只含公開網站的回應文字，不含金鑰)。"""
    import json as _json
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, _json.JSONDecodeError):
        return "回應不是 JSON：" + " ".join(str(exc.doc or "")[:80].split())
    return type(exc).__name__


def fetch_json(url, timeout=15, retries=3, backoff_sec=2.0):
    """
    取得 JSON。對網路錯誤、逾時、HTTP 429/5xx 與非 JSON 回應 (常見於被限流時回傳 HTML) 進行指數退避重試；
    4xx (429 以外) 直接拋出，不浪費時間重試。
    """
    host = urlparse(url).netloc
    if _block_streak.get(host, 0) >= BLOCK_STREAK_LIMIT:
        raise HostBlockedError(f"{host} 連續 {BLOCK_STREAK_LIMIT} 次被對方中斷，本輪暫停對它發請求")
    last_exc = None
    for attempt in range(max(1, retries)):
        if _block_streak.get(host, 0) >= BLOCK_STREAK_LIMIT:
            break
        _respect_rate_limit(host)
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": _USER_AGENT,
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
                headers = getattr(resp, "headers", None)
                encoding = (headers.get("Content-Encoding", "") if headers else "").lower().strip()
                raw = resp.read()
                if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                elif "deflate" in encoding:
                    try:
                        raw = zlib.decompress(raw)
                    except zlib.error:
                        raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                data = json.loads(raw.decode("utf-8"))
            _block_streak[host] = 0
            return data
        except Exception as exc:  # noqa: BLE001 — 由 _is_retryable 判斷
            last_exc = exc
            if _looks_blocked(exc):
                _block_streak[host] = _block_streak.get(host, 0) + 1
                if _block_streak[host] >= BLOCK_STREAK_LIMIT:
                    logger.warning("%s 連續 %d 次被對方中斷，本輪暫停對它發請求", host, _block_streak[host])
            if not _is_retryable(exc) or attempt == retries - 1:
                break
            wait = backoff_sec * (2 ** attempt)
            logger.warning("fetch_json 失敗 (%s: %s)，%.1f 秒後重試 %d/%d：%s",
                           type(exc).__name__, exc, wait, attempt + 1, retries - 1, url)
            time.sleep(wait)
    raise last_exc
