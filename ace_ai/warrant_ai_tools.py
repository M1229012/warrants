"""艾斯 AI 問答機器人的資料工具層（read-only）。

設計原則：
1. 所有數值都由既有週報主程式（K_function_warrant_report_20260530.py）的函式計算，
   這裡只負責「呼叫、篩選、聚合、整理成精簡 JSON」，不重寫第二套演算法。
2. 主程式以 importlib 載入一次；載入前強制設定唯讀旗標，
   避免 Discord 查詢的短區間權證資料被寫回 Google Sheet 快照。
3. 每個 Tool 只回傳回答問題需要的少量欄位，禁止把整張工作表或完整歷史交給 Gemini。
4. Discord AI 自己的快取一律使用 ``discord_ai_*`` 命名空間，
   不寫入、也不覆蓋週報的 weekly_keypoints / news_points 快取。
"""

from __future__ import annotations

import contextvars
import difflib
import importlib.util
import html
import json
import math
import os
import re
import sys
import threading
import time
import weakref
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from bollinger_analysis import analyze_bollinger
import local_market_cache


# ============================================================
# 環境設定
# ============================================================

_SECRET_IN_TEXT_RE = re.compile(r"((?:token|key|apikey|api_key|access_token|password|secret)=)[^&\s'\"]+", re.I)


def err_text(exc: BaseException, limit: int = 160) -> str:
    """Log 用的錯誤說明：類型＋訊息（遮掉網址裡的 token／key），讓 Log 看得出錯在哪。"""
    message = _SECRET_IN_TEXT_RE.sub(r"\1***", str(exc) or "").replace("\n", " ").strip()
    return f"{type(exc).__name__}: {message[:limit]}" if message else type(exc).__name__


def _env_int(name: str, default: int) -> int:
    """讀取整數環境變數；格式錯誤時回傳預設值。"""
    try:
        return int(str(os.getenv(name, str(default))).strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    """讀取浮點數環境變數；格式錯誤時回傳預設值。"""
    try:
        return float(str(os.getenv(name, str(default))).strip())
    except ValueError:
        return default


CORE_SCRIPT_ENV = "WARRANT_CORE_SCRIPT"
DEFAULT_CORE_SCRIPT = "K_function_warrant_report_20260530.py"
CORE_MODULE_NAME = "warrant_report_core"

# 週報產圖使用 fetch_stock_data_yf(stock_code, period="180d") 後取最後 70 根 K 棒；
# Discord AI 必須使用同一個抓取區間，大量區才會與圖卡完全一致。
PRICE_FETCH_PERIOD = "180d"

TTL_PRICE_SECONDS = _env_int("DISCORD_AI_TTL_PRICE_SECONDS", 600)
TTL_WARRANT_SECONDS = _env_int("DISCORD_AI_TTL_WARRANT_SECONDS", 1200)
TTL_NEWS_SECONDS = _env_int("DISCORD_AI_TTL_NEWS_SECONDS", 2700)
TTL_SHEET_SECONDS = _env_int("DISCORD_AI_TTL_SHEET_SECONDS", 1800)
TTL_BRANCH_PERF_SECONDS = _env_int("DISCORD_AI_TTL_BRANCH_PERF_SECONDS", 21600)
TTL_REFERENCE_SECONDS = _env_int("DISCORD_AI_TTL_REFERENCE_SECONDS", 43200)

WARRANT_TOPN = _env_int("DISCORD_AI_WARRANT_TOPN", 8)
WARRANT_JOIN_TOPN = _env_int("DISCORD_AI_WARRANT_JOIN_TOPN", 15)
HIGH_WIN_RATE_PCT = _env_float("DISCORD_AI_HIGH_WIN_RATE_PCT", 60.0)
# 分點相關問題一律先讀 Google Sheet（回測追蹤分點、A～E 事件、每日賣出明細）。
# MoneyDJ 即時逐權證抓取很吃記憶體與時間，只在明確開啟時才用。
LIVE_FLOW_ENABLE = os.getenv("DISCORD_AI_LIVE_FLOW_ENABLE", "0").strip().lower() in ("1", "true", "yes", "on")
MONEYDJ_TOP_ENABLE = os.getenv("DISCORD_AI_MONEYDJ_TOP_ENABLE", "0").strip().lower() in ("1", "true", "yes", "on")
CHART_MARK_MAX_EVENTS = _env_int("DISCORD_AI_CHART_MARK_MAX_EVENTS", 12)
# 隔日衝：買進後 N 個交易日內就「全部出清」的 A～E 事件，不在 K 線標註與分點動向表顯示（只影響顯示，不改回測勝率與評分）。
DAYTRADE_MAX_HOLD_DAYS = _env_int("DISCORD_AI_DAYTRADE_MAX_HOLD_DAYS", 2)
SHEET_CHIPS_MIN_SELL_AMOUNT = _env_float("DISCORD_AI_SHEET_CHIPS_MIN_SELL_AMOUNT", 100_000.0)
SMALL_SAMPLE_EVENTS = _env_int("DISCORD_AI_SMALL_SAMPLE_EVENTS", 10)
SHEET_QUERY_MAX_ROWS = 100
NEWS_MAX_ITEMS = _env_int("DISCORD_AI_NEWS_MAX_ITEMS", 15)          # 10-20（測試版移植）：8→15，AI 參考更多新聞
NEWS_SUMMARY_MAX_CHARS = 160
# 新聞：鉅亨網新聞搜尋 API（用股票代號查，含內文）優先，再補既有六來源標題。
# 不再抓一般新聞網站原文：Google News 連結解碼會卡住，大量解析網頁也曾讓 Discord 心跳逾時斷線。
NEWS_CNYES_ENABLE = os.getenv("DISCORD_AI_NEWS_CNYES_ENABLE", "1").strip().lower() in ("1", "true", "yes", "on")
CNYES_SEARCH_URL = "https://ess.api.cnyes.com/ess/api/v1/news/keyword"
CNYES_NEWS_PAGE_URL = "https://news.cnyes.com/news/id/{}"
NEWS_LOOKBACK_DAYS = _env_int("DISCORD_AI_NEWS_LOOKBACK_DAYS", 14)
NEWS_CNYES_MAX_ITEMS = _env_int("DISCORD_AI_NEWS_CNYES_MAX_ITEMS", 12)   # 10-20：8→12
NEWS_CNYES_BODY_ITEMS = _env_int("DISCORD_AI_NEWS_CNYES_BODY_ITEMS", 8)   # 10-20：5→8 篇抓內文（法說會內容在內文）
NEWS_ARTICLE_TIMEOUT = _env_float("DISCORD_AI_NEWS_ARTICLE_TIMEOUT", 6.0)
NEWS_BODY_BATCH_TIMEOUT = _env_float("DISCORD_AI_NEWS_BODY_BATCH_TIMEOUT", 4.0)   # 10-07：8→4 秒，鉅亨內文逾時不拖住回答
NEWS_CONTENT_MAX_CHARS = _env_int("DISCORD_AI_NEWS_CONTENT_MAX_CHARS", 1500)
TAIPEI_TZ = timezone(timedelta(hours=8))
TEXT_CELL_MAX_CHARS = 120

# ============================================================
# API 使用量 / 背景額度保護
# ============================================================

_API_LOCK = threading.RLock()
_API_EVENTS = defaultdict(lambda: deque(maxlen=5000))
_API_TOTALS = defaultdict(int)
_API_ERRORS = defaultdict(int)
_API_LATENCY = defaultdict(lambda: [0.0, 0])
_API_PRIORITY = threading.local()
_API_REQUEST_LOCAL = threading.local()
_API_REQUEST_COUNTS = defaultdict(lambda: defaultdict(int))
_API_REQUEST_LATENCY = defaultdict(lambda: defaultdict(float))
_API_REQUEST_LOCK = threading.RLock()
FUGLE_BACKGROUND_LIMIT_PER_MIN = max(1, _env_int("DISCORD_AI_FUGLE_BACKGROUND_LIMIT_PER_MIN", 15))
FUGLE_USER_RESERVE_PER_MIN = max(1, _env_int("DISCORD_AI_FUGLE_USER_RESERVE_PER_MIN", 20))
FUGLE_HARD_LIMIT_PER_MIN = min(59, max(10, _env_int("DISCORD_AI_FUGLE_HARD_LIMIT_PER_MIN", 55)))
FINMIND_USAGE_TTL = max(60, _env_int("DISCORD_AI_FINMIND_USAGE_TTL", 300))
_FINMIND_USAGE_CACHE = {"at": 0.0, "data": {}}


def json_safe(value: Any) -> Any:
    """json.dumps 的 default：numpy 的 bool_／int64／float64／陣列都不是 JSON 型別，
    直接丟進去會出現「Object of type bool is not JSON serializable」。"""
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, (pd.Timestamp, datetime)):
        return str(value)
    return str(value)


def record_api_event(provider: str, *, status: int = 200, latency: float = 0.0, detail: str = "") -> None:
    now = time.time()
    key = str(provider or "unknown")
    with _API_LOCK:
        _API_TOTALS[key] += 1
        _API_EVENTS[key].append(now)
        if status and int(status) >= 400:
            _API_ERRORS[key] += 1
        bucket = _API_LATENCY[key]
        bucket[0] += max(0.0, float(latency or 0.0)); bucket[1] += 1
    request_id = str(getattr(_API_REQUEST_LOCAL, "request_id", "") or "")
    if request_id:
        with _API_REQUEST_LOCK:
            _API_REQUEST_COUNTS[request_id][key] += 1
            _API_REQUEST_LATENCY[request_id][key] += max(0.0, float(latency or 0.0))




@contextmanager
def api_request_scope(request_id: str):
    """把 API 呼叫歸到單次 Discord 問答；worker thread 也可顯式帶入同一 request_id。"""
    old = str(getattr(_API_REQUEST_LOCAL, "request_id", "") or "")
    _API_REQUEST_LOCAL.request_id = str(request_id or "")
    try:
        yield
    finally:
        _API_REQUEST_LOCAL.request_id = old


def request_api_usage(request_id: str, *, clear: bool = False) -> Dict[str, Any]:
    rid = str(request_id or "")
    if not rid:
        return {}
    with _API_REQUEST_LOCK:
        counts = dict(_API_REQUEST_COUNTS.get(rid) or {})
        latency = dict(_API_REQUEST_LATENCY.get(rid) or {})
        result = {k: {"calls": int(v), "latency": round(float(latency.get(k, 0.0)), 3)} for k, v in counts.items()}
        if clear:
            _API_REQUEST_COUNTS.pop(rid, None)
            _API_REQUEST_LATENCY.pop(rid, None)
        return result


def run_tool_scoped(name: str, kwargs: Dict[str, Any], cancel_event: threading.Event, request_id: str = "") -> "ToolResult":
    with api_request_scope(request_id):
        return run_tool(name, kwargs, cancel_event)


def api_usage_snapshot() -> Dict[str, Any]:
    now = time.time()
    with _API_LOCK:
        result = {}
        for key in set(_API_TOTALS) | set(_API_EVENTS):
            events = _API_EVENTS[key]
            per_min = sum(1 for ts in events if now - ts <= 60)
            per_10m = sum(1 for ts in events if now - ts <= 600)
            total_latency, count = _API_LATENCY[key]
            result[key] = {"last_60s": per_min, "last_10m": per_10m, "process_total": _API_TOTALS[key],
                           "errors": _API_ERRORS[key], "avg_latency": round(total_latency / count, 3) if count else 0.0}
        return result


@contextmanager
def api_priority(priority: str):
    old = getattr(_API_PRIORITY, "value", "user")
    _API_PRIORITY.value = priority
    try:
        yield
    finally:
        _API_PRIORITY.value = old


def current_api_priority() -> str:
    return getattr(_API_PRIORITY, "value", "user")


# 富果每分鐘名額：先預留再打（原本「先看最近 60 秒打了幾次、答完才記一筆」，多條執行緒同時查會一起通過檢查而超用）。
# 每次實際送出的請求（含換金鑰重試）都先拿一個名額；使用者最多等 12 秒，背景工作拿不到就讓位。
_FUGLE_SLOTS: "deque[float]" = deque()
_FUGLE_SLOT_LOCK = threading.Lock()


def _fugle_background_cap() -> int:
    return min(FUGLE_BACKGROUND_LIMIT_PER_MIN, max(1, 60 - FUGLE_USER_RESERVE_PER_MIN))


def _fugle_slots_used(now: Optional[float] = None) -> int:
    now = time.monotonic() if now is None else now
    with _FUGLE_SLOT_LOCK:
        while _FUGLE_SLOTS and now - _FUGLE_SLOTS[0] > 60:
            _FUGLE_SLOTS.popleft()
        return len(_FUGLE_SLOTS)


def _reserve_fugle_slot(max_wait: float = 12.0) -> None:
    background = current_api_priority() == "background"
    cap = _fugle_background_cap() if background else FUGLE_HARD_LIMIT_PER_MIN
    started = time.monotonic()
    while True:
        now = time.monotonic()
        with _FUGLE_SLOT_LOCK:
            while _FUGLE_SLOTS and now - _FUGLE_SLOTS[0] > 60:
                _FUGLE_SLOTS.popleft()
            if len(_FUGLE_SLOTS) < cap:
                _FUGLE_SLOTS.append(now)
                return
            wait_for = 60.05 - (now - _FUGLE_SLOTS[0])
        if background:
            raise ToolDataError("富果背景額度已保留給使用者查詢")
        if time.monotonic() - started >= max_wait:
            raise ToolDataError("富果即時行情額度暫時繁忙，已保留避免超過每分鐘限制")
        time.sleep(max(0.2, min(2.0, wait_for)))


def fugle_background_allowed() -> bool:
    return _fugle_slots_used() < _fugle_background_cap()


FINMIND_BACKGROUND_MIN_REMAINING = float(os.getenv("DISCORD_AI_FINMIND_BACKGROUND_MIN_REMAINING", "0.5") or 0.5)
_FM_BG_LOGGED = {"day": ""}


_LOCAL_ONLY = threading.local()


@contextmanager
def local_only():
    """10-08：背景重算型態分數只用本地底庫，整條呼叫鏈（日K、公司行動）都不打 FinMind。"""
    old = getattr(_LOCAL_ONLY, "on", False)
    previous_bundles = getattr(_LOCAL_ONLY, "bundles", None)
    _LOCAL_ONLY.bundles = {}
    _LOCAL_ONLY.on = True
    try:
        yield
    finally:
        _LOCAL_ONLY.on = old
        _LOCAL_ONLY.bundles = previous_bundles


def finmind_background_allowed() -> bool:
    """背景作業（補資料、算分數）只在目前 Token 還剩一半以上額度時才用 FinMind（10-04：會員優先）。
    第一支用到一半就停，第二支完整留給會員；查不到用量時保守不用。local_only() 內一律不用。"""
    if getattr(_LOCAL_ONLY, "on", False):
        return False
    tokens = finmind_tokens()
    if tokens and current_finmind_token() != tokens[0]:
        return False                              # 10-07：背景只用第一支；第一支冷卻後第二、三支完整留給會員
    usage = finmind_usage()
    limit, remaining = usage.get("limit") or 0, usage.get("remaining")
    ok = bool(usage.get("available") and limit and remaining is not None and remaining >= limit * FINMIND_BACKGROUND_MIN_REMAINING)
    if not ok:
        day = taipei_now().strftime("%Y-%m-%d")
        if _FM_BG_LOGGED["day"] != day:
            _FM_BG_LOGGED["day"] = day
            print(f"ℹ️ FinMind 背景暫停｜剩餘 {remaining}／{limit}（保留給會員）；公司行動改用證交所與本地資料", flush=True)
    return ok


def finmind_usage(force: bool = False) -> Dict[str, Any]:
    token = current_finmind_token()
    if not token:
        return {"available": False, "reason": "no_token"}
    now = time.time()
    with _API_LOCK:
        if not force and now - float(_FINMIND_USAGE_CACHE.get("at", 0)) < FINMIND_USAGE_TTL:
            return dict(_FINMIND_USAGE_CACHE.get("data") or {})
    try:
        kf = core()
        started = time.perf_counter()
        response = kf.get_thread_session().get(
            "https://api.web.finmindtrade.com/v2/user_info",
            headers={"Authorization": f"Bearer {token}"}, timeout=(4, 6))
        status = int(response.status_code)
        record_api_event("FinMindUsage", status=status, latency=time.perf_counter()-started)
        response.raise_for_status()
        payload = response.json() or {}
        data = {"available": True, "used": int(payload.get("user_count") or 0),
                "limit": int(payload.get("api_request_limit") or 0)}
        data["remaining"] = max(0, data["limit"] - data["used"]) if data["limit"] else None
    except Exception as exc:
        data = {"available": False, "reason": type(exc).__name__}
    with _API_LOCK:
        _FINMIND_USAGE_CACHE["at"] = now; _FINMIND_USAGE_CACHE["data"] = dict(data)
    return data


# Bot 行程強制唯讀。這些值只影響 Discord Bot 自己的 process，不影響 GitHub Actions。
# - 關閉 Action 主控並啟用純 Live：fetch_warrant_events_full_market 不讀也不寫 Google Sheet 權證快照。
# - 關閉強制刷新：避免 WARRANT_CACHE_FORCE_REFRESH 讓快照寫入條件成立。
# - 關閉 Gemini Google Sheet 快取寫入與快取試算表自動建立。
_READ_ONLY_FORCED_ENV = {
    "WARRANT_ACTION_REFRESH_CONTROLS_REPORT_DATA": "0",
    "WARRANT_REPORT_LIVE_ONLY": "1",
    "WARRANT_ALWAYS_REFRESH_WARRANT_FLOW": "0",
    "WARRANT_CACHE_FORCE_REFRESH": "0",
    "WARRANT_LOCAL_CACHE_FORCE_REFRESH": "0",
    "WARRANT_LLM_CACHE_FORCE_REFRESH": "0",
    "WARRANT_ACTION_CACHE_ONLY_MODE": "0",
    "WARRANT_GSHEET_LLM_CACHE_WRITE_ENABLE": "0",
    "WARRANT_CACHE_GOOGLE_SHEET_AUTO_CREATE": "0",
}

# Bot 行程的預設值；使用者若在 Railway 另外設定，以使用者設定為準。
# Discord 問答不適合原本週報 5 次重試 × 遞增等待，預設縮短為 2 次。
_BOT_DEFAULT_ENV = {
    "MPLBACKEND": "Agg",
    "WARRANT_GEMINI_RETRY_TIMES": "2",
    "WARRANT_GEMINI_RETRY_BASE_WAIT": "2",
    "WARRANT_REPORT_TIMING_ENABLE": "0",
    # Railway 記憶體遠小於 GitHub Actions runner：MoneyDJ 併發從週報的 40／50 降到 12，
    # 並關閉「精選五分點 × 每支權證」補查（週報圖卡專用，單檔股票可多出上千組請求）。
    "WARRANT_MONEYDJ_RANGE_API4_WORKERS": "12",
    "WARRANT_MONEYDJ_RANGE_API5_WORKERS": "12",
    "WARRANT_HYBRID_MONEYDJ_API4_WORKERS": "12",
    "WARRANT_HYBRID_MONEYDJ_API5_WORKERS": "12",
    "WARRANT_SELECTED_BRANCH_FLOW_ENABLE": "0",
}


# ============================================================
# 主程式載入
# ============================================================

_CORE_MODULE = None
_CORE_LOCK = threading.Lock()


class ToolDataError(RuntimeError):
    """Tool 取得資料失敗；訊息會轉成 Discord 可讀的中文說明。"""


class ToolSourceError(ToolDataError):
    """資料來源暫時失敗（網路、服務錯誤）：和「資料不足／額度保留」不同，背景可以稍後重試。"""


class SheetUnavailableError(ToolDataError):
    """Google Sheet 無法連線或工作表不存在。"""


def _resolve_core_script_path() -> str:
    """找出週報主程式路徑：優先環境變數，其次 repo 根目錄（本檔在 ace_ai/ 子資料夾），最後同資料夾。"""
    configured = os.getenv(CORE_SCRIPT_ENV, "").strip()
    if configured:
        return os.path.abspath(configured)
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(os.path.dirname(here), DEFAULT_CORE_SCRIPT),
        os.path.join(here, DEFAULT_CORE_SCRIPT),
    ]
    return next((path for path in candidates if os.path.isfile(path)), candidates[0])


def normalize_gcp_service_key_env() -> None:
    """容錯整理 GCP_SERVICE_KEY：去掉誤貼的變數名稱、前後引號與三引號，驗證是合法 JSON 後壓成一行。

    Railway 等平台的變數值不適合多行，常見誤貼會讓主程式出現「GCP_SERVICE_KEY 解析失敗」。
    這裡只印出狀態與 client_email，絕不印出金鑰內容。
    """
    raw = os.environ.get("GCP_SERVICE_KEY", "")
    if not raw.strip():
        print("❌ GCP_SERVICE_KEY 未設定：Google Sheet 相關功能（分點勝率、A～E 事件、本週精選）無法使用")
        return
    text = raw.strip()
    text = re.sub(r"^\s*GCP_SERVICE_KEY\s*=\s*", "", text)
    # 整段被當成 JSON 字串存起來（外層雙引號＋內層 \"）時，先解一層字串。
    try:
        decoded = json.loads(text)
        if isinstance(decoded, str):
            text = decoded.strip()
    except json.JSONDecodeError:
        pass
    for _ in range(3):
        stripped = text.strip()
        for quote in ("'''", '"""', '"', "'"):
            if len(stripped) > 2 * len(quote) and stripped.startswith(quote) and stripped.endswith(quote):
                stripped = stripped[len(quote):-len(quote)].strip()
        if stripped == text:
            break
        text = stripped
    try:
        info = json.loads(text)
    except json.JSONDecodeError:
        try:
            info = json.loads(text.encode("utf-8").decode("unicode_escape"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            print(
                f"❌ GCP_SERVICE_KEY 不是完整 JSON（長度 {len(raw)} 字元，開頭 {raw.strip()[:3]!r}）｜{exc}｜"
                "請把 JSON 壓成單行後重新貼上"
            )
            return
    if not isinstance(info, dict) or info.get("type") != "service_account" or "private_key" not in info:
        print("❌ GCP_SERVICE_KEY 內容不是服務帳號金鑰（缺少 type=service_account 或 private_key）")
        return
    os.environ["GCP_SERVICE_KEY"] = json.dumps(info, ensure_ascii=False, separators=(",", ":"))
    print(f"✅ GCP_SERVICE_KEY 格式正確｜服務帳號 {info.get('client_email', '-')}（請確認試算表已共用給這個 email）")


def apply_bot_process_env() -> Dict[str, str]:
    """在載入主程式前設定 Bot 行程專用環境變數，回傳被強制覆寫的項目。"""
    normalize_gcp_service_key_env()
    overridden = {}
    for key, value in _READ_ONLY_FORCED_ENV.items():
        previous = os.environ.get(key)
        if previous is not None and previous != value:
            overridden[key] = previous
        os.environ[key] = value
    for key, value in _BOT_DEFAULT_ENV.items():
        os.environ.setdefault(key, value)
    return overridden


# ============================================================
# FinMind 多組 Token：第一支失效（Token 錯誤、授權失敗）自動改用下一支
# 只在 Bot 行程內包裝主程式的函式，不修改主程式檔，GitHub Actions 週報不受影響。
# ============================================================

_FINMIND_TOKEN_LOCK = threading.Lock()
# blocked：token → (解除時間 monotonic, 原因)。授權失敗（illegal／401／403）停用較久；429／逾時／5xx 只短暫冷卻。
_FINMIND_TOKEN_STATE: Dict[str, Any] = {"index": 0, "blocked": {}}
FINMIND_AUTH_COOLDOWN = _env_float("DISCORD_AI_FINMIND_AUTH_COOLDOWN", 12 * 3600.0)
FINMIND_TRANSIENT_COOLDOWN = _env_float("DISCORD_AI_FINMIND_TRANSIENT_COOLDOWN", 60.0)
_FINMIND_TRANSIENT_RE = re.compile(r"429|too many|rate limit|timed? ?out|timeout|50[0-4]|connection|temporarily", re.I)
# 每小時額度用完（Requests reach the upper limit）：冷卻到額度大致恢復，期間直接改走備援，不再等
_FINMIND_QUOTA_RE = re.compile(r"upper limit|額度超限|RateLimit", re.I)
FINMIND_QUOTA_COOLDOWN = _env_float("DISCORD_AI_FINMIND_QUOTA_COOLDOWN", 600.0)
# 主程式遇到額度超限會「所有 worker 暫停」60→300 秒重試 4 次（週報批次合理，但會員一題會卡十幾分鐘）；
# Bot 行程內改成不等待、直接丟錯，由上面的冷卻＋富果日K備援接手。GitHub Actions 不受影響。
BOT_FINMIND_RATE_LIMIT_RETRIES = max(0, _env_int("DISCORD_AI_FINMIND_RATE_LIMIT_RETRIES", 0))


class FinMindUnavailable(RuntimeError):
    """所有 FinMind Token 都在停用／冷卻中：直接快速失敗，改走備援，不再每個請求重撞一次。"""


def _token_healthy(token: str) -> bool:
    blocked = _FINMIND_TOKEN_STATE.setdefault("blocked", {}).get(token)
    return not blocked or blocked[0] <= time.monotonic()


def mark_finmind_token(token: str, reason: str, transient: bool, seconds: Optional[float] = None) -> None:
    """授權失敗＝這個行程內長時間停用；暫時性錯誤（429／逾時／5xx）＝短暫冷卻，不判定 Token 無效。"""
    if not token:
        return
    seconds = float(seconds if seconds is not None else FINMIND_TRANSIENT_COOLDOWN if transient else FINMIND_AUTH_COOLDOWN)
    with _FINMIND_TOKEN_LOCK:
        _FINMIND_TOKEN_STATE.setdefault("blocked", {})[token] = (time.monotonic() + seconds, str(reason)[:160])
    tokens = finmind_tokens()
    label = f"#{tokens.index(token) + 1}" if token in tokens else "?"
    print(f"⚠️ FinMind Token {label} {'暫時冷卻' if transient else '停用'} {seconds:.0f} 秒｜{str(reason)[:160]}", flush=True)


def finmind_tokens() -> List[str]:
    """FINMIND_API_TOKEN（可用逗號／空白／換行放多支）＋FINMIND_API_TOKEN_2；順序即優先順序，重複的只算一次。"""
    tokens: List[str] = []
    for name in ("FINMIND_API_TOKEN", "FINMIND_API_TOKEN_2"):
        for part in re.split(r"[,;\s]+", os.getenv(name, "").strip()):
            if part and part.lower() != "bearer" and part not in tokens:
                tokens.append(part)
    return tokens


def current_finmind_token() -> str:
    """目前優先的 Token；跳過停用／冷卻中的。全部不可用時回空字串。"""
    tokens = finmind_tokens()
    if not tokens:
        return ""
    with _FINMIND_TOKEN_LOCK:
        start = _FINMIND_TOKEN_STATE["index"] % len(tokens)
        for offset in range(len(tokens)):
            token = tokens[(start + offset) % len(tokens)]
            if _token_healthy(token):
                return token
    return ""


def _finmind_token_failed(kf, exc: BaseException) -> bool:
    """Token 本身的問題才換下一支；參數錯、查無資料、網路逾時換 Token 也沒用。"""
    auth_error = getattr(kf, "FinMindAuthorizationError", None)
    if auth_error is not None and isinstance(exc, auth_error):
        return True
    message = str(exc).lower()
    return "token" in message and any(word in message for word in ("illegal", "invalid", "expired", "not found"))


def rotate_finmind_token(reason: str = "", failed: str = "") -> bool:
    """換到下一支 Token；只有一支時回傳 False。failed＝剛失敗的 Token，避免多執行緒同時失敗時連跳兩支。"""
    tokens = finmind_tokens()
    if len(tokens) < 2:
        return False
    with _FINMIND_TOKEN_LOCK:
        now = _FINMIND_TOKEN_STATE["index"] % len(tokens)
        if failed and tokens[now] != failed:
            return True   # 別的執行緒已經換過了，直接用新的重試
        _FINMIND_TOKEN_STATE["index"] = now + 1
        after = (now + 1) % len(tokens)
    print(f"⚠️ FinMind Token #{now + 1} 失敗，改用 #{after + 1}｜{str(reason)[:160]}", flush=True)
    return True


def install_finmind_failover(kf) -> None:
    """包裝主程式的 _require_finmind_token／_finmind_get_data：主程式所有 FinMind 請求都會讀目前這支 Token，
    Token 失效時換下一支重試（每支最多試一次）。"""
    if getattr(kf, "_ace_finmind_failover", False) or not hasattr(kf, "_finmind_get_data"):
        return
    original_require = getattr(kf, "_require_finmind_token", None)
    original_get = kf._finmind_get_data

    def require_token() -> str:
        token = current_finmind_token()
        if token:
            return token
        if finmind_tokens():
            raise FinMindUnavailable("FinMind Token 全部停用或冷卻中")
        if original_require is None:
            raise RuntimeError("找不到 FINMIND_API_TOKEN")
        return original_require()

    def get_with_failover(*args, **kwargs):
        tokens = finmind_tokens()
        attempts = max(1, len(tokens))
        for attempt in range(attempts):
            token = current_finmind_token()
            if tokens and not token:
                # Circuit breaker：全部 Token 都不可用，快速失敗讓呼叫端改走備援，不再每題重撞
                raise FinMindUnavailable("FinMind Token 全部停用或冷卻中，略過 FinMind")
            try:
                return original_get(*args, **kwargs)
            except FinMindUnavailable:
                raise
            except Exception as exc:
                if _finmind_token_failed(kf, exc):
                    mark_finmind_token(token, str(exc), transient=False)
                elif tokens and _FINMIND_QUOTA_RE.search(f"{type(exc).__name__} {exc}"):
                    # 額度用完：單一 Token 也冷卻，冷卻期間所有請求直接走備援（不再每題重撞、也不卡住）
                    mark_finmind_token(token, str(exc), transient=True, seconds=FINMIND_QUOTA_COOLDOWN)
                elif len(tokens) > 1 and _FINMIND_TRANSIENT_RE.search(f"{type(exc).__name__} {exc}"):
                    mark_finmind_token(token, str(exc), transient=True)   # 429／逾時／5xx：短暫冷卻，不判定無效
                else:
                    raise
                if attempt + 1 >= attempts:
                    raise

    kf._require_finmind_token = require_token
    kf._finmind_get_data = get_with_failover
    kf._ace_finmind_failover = True
    if hasattr(kf, "FINMIND_RATE_LIMIT_RETRIES"):
        kf.FINMIND_RATE_LIMIT_RETRIES = BOT_FINMIND_RATE_LIMIT_RETRIES
    count = len(finmind_tokens())
    if count > 1:
        print(f"🔑 FinMind Token：共 {count} 支，第一支失效時自動改用下一支", flush=True)


def core():
    """載入並回傳週報主程式模組（整個行程只載入一次）。

    主程式的 main() 受 ``if __name__ == "__main__"`` 保護，import 時只會讀取設定與註冊字型，
    不會自動產生週報。
    """
    global _CORE_MODULE
    if _CORE_MODULE is not None:
        return _CORE_MODULE
    with _CORE_LOCK:
        if _CORE_MODULE is not None:
            return _CORE_MODULE
        path = _resolve_core_script_path()
        if not os.path.isfile(path):
            raise ToolDataError(
                f"找不到週報主程式：{path}｜請確認檔案存在或設定 {CORE_SCRIPT_ENV}"
            )
        overridden = apply_bot_process_env()
        for key, previous in overridden.items():
            print(f"🔒 Discord AI 唯讀保護：{key} 原值 {previous!r} 已改為 {_READ_ONLY_FORCED_ENV[key]!r}")
        started = time.perf_counter()
        spec = importlib.util.spec_from_file_location(CORE_MODULE_NAME, path)
        if spec is None or spec.loader is None:
            raise ToolDataError(f"無法載入週報主程式：{path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[CORE_MODULE_NAME] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(CORE_MODULE_NAME, None)
            raise
        install_finmind_failover(module)
        _CORE_MODULE = module
        print(
            f"✅ Discord AI 已載入週報主程式：{os.path.basename(path)}｜"
            f"{time.perf_counter() - started:.2f} 秒｜REPORT_LIVE_ONLY={module.REPORT_LIVE_ONLY}"
        )
        return module


# ============================================================
# 共用工具：TTL 快取、數值整理、日期
# ============================================================

_ALL_TTL_CACHES: "weakref.WeakSet" = weakref.WeakSet()   # 11-19 所有 TTLCache，給定時清過期資料用


class TTLCache:
    """Discord AI 專用的記憶體 TTL 快取；所有 key 自動加上 discord_ai_ 前綴。

    同一個 key 同時被多個 Tool 要求時，只會有一個執行緒真正去抓資料，其餘等待結果。
    """

    def __init__(self, namespace: str = "discord_ai") -> None:
        self.namespace = namespace
        self._data: Dict[str, Tuple[float, Any]] = {}
        self._owner: Dict[str, int] = {}      # key → 建立它的執行緒（背景只清自己的）
        self._lock = threading.Lock()
        self._key_locks: Dict[str, threading.Lock] = {}
        self._idle_locks: Dict[str, threading.Lock] = {}   # 11-19 上一輪清理時已閒置的 key lock
        _ALL_TTL_CACHES.add(self)

    def _full_key(self, key: str) -> str:
        return f"{self.namespace}_{'closed' if closed_quotes_only() else 'admin_live'}_{key}"

    def get(self, key: str) -> Tuple[bool, Any]:
        """回傳 (是否命中, 值)。"""
        full_key = self._full_key(key)
        with self._lock:
            item = self._data.get(full_key)
            if item is None:
                return False, None
            expires_at, value = item
            if expires_at < time.time():
                self._data.pop(full_key, None)
                # 過期的 key 若沒有執行緒正在計算，一併清掉它的 lock（長期大量不同查詢時不累積）
                key_lock = self._key_locks.get(full_key)
                if key_lock is not None and not key_lock.locked():
                    del self._key_locks[full_key]
                return False, None
            return True, value

    MAX_ENTRIES = max(100, _env_int("DISCORD_AI_CACHE_MAX_ENTRIES", 5000))

    def invalidate(self, prefixes: Sequence[str]) -> int:
        """刪掉 key 以這些前綴開頭的快取；回傳刪了幾筆。"""
        heads = tuple(f"{self.namespace}_{mode}_{p}" for mode in ("closed", "admin_live") for p in prefixes)
        with self._lock:
            doomed = [k for k in self._data if k.startswith(heads)]
            for k in doomed:
                del self._data[k]
                self._owner.pop(k, None)
        return len(doomed)

    def remaining(self, key: str) -> float:
        """快取還剩幾秒到期（沒有＝0）；背景提前更新用。"""
        with self._lock:
            item = self._data.get(self._full_key(key))
        return max(0.0, item[0] - time.time()) if item else 0.0

    def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        with self._lock:
            full_key = self._full_key(key)
            self._data[full_key] = (time.time() + max(1.0, float(ttl_seconds)), value)
            self._owner[full_key] = threading.get_ident()
            if len(self._data) > self.MAX_ENTRIES:
                self._evict()

    def snapshot_keys(self) -> set:
        with self._lock:
            return set(self._data)

    def drop_new_since(self, before: set) -> int:
        """刪掉 before 之後才新增、且由目前執行緒建立的 key（10-08：同時段會員查詢建立的快取不刪）。"""
        me = threading.get_ident()
        with self._lock:
            doomed = [k for k in self._data if k not in before and self._owner.get(k) == me]
            for k in doomed:
                del self._data[k]
                self._owner.pop(k, None)
        return len(doomed)

    def _evict(self) -> None:
        """超過上限：先清過期，仍超過就淘汰最快到期的，留到上限的九成；沒在用的 key lock 一併清掉。呼叫端持有 _lock。"""
        now = time.time()
        for k in [k for k, (exp, _) in self._data.items() if exp < now]:
            del self._data[k]
            self._owner.pop(k, None)
        extra = len(self._data) - int(self.MAX_ENTRIES * 0.9)
        if extra > 0:
            for k, _ in sorted(self._data.items(), key=lambda kv: kv[1][0])[:extra]:
                del self._data[k]
                self._owner.pop(k, None)
        for k in [k for k, lock in self._key_locks.items() if k not in self._data and not lock.locked()]:
            del self._key_locks[k]

    def sweep_expired(self) -> int:
        """11-19：清掉已過期的資料（原本只在超過上限或同 key 再被查時才清，過期的資料表會一直佔記憶體）。

        只刪「已過期」的：這些 get() 本來就會當作沒命中、重新抓，所以命中率與結果都不變。
        key lock 要連續兩輪清理都閒置（沒資料、沒人拿著）才刪，避免和剛拿到 lock 還沒鎖上的執行緒撞到。
        資料表在鎖外才真正釋放，不讓查詢等這把鎖。回傳清掉幾筆。
        """
        now = time.time()
        with self._lock:
            doomed = [k for k, (exp, _) in self._data.items() if exp < now]
            dropped = [self._data.pop(k) for k in doomed]
            for k in doomed:
                self._owner.pop(k, None)
            idle = {k: lock for k, lock in self._key_locks.items() if k not in self._data and not lock.locked()}
            for k, lock in idle.items():
                if self._idle_locks.get(k) is lock:
                    del self._key_locks[k]
            self._idle_locks = {k: lock for k, lock in idle.items() if k in self._key_locks}
        del dropped
        return len(doomed)

    def get_or_compute(self, key: str, ttl_seconds: float, compute: Callable[[], Any]) -> Tuple[Any, bool]:
        """命中就回傳快取；否則執行 compute 並寫入。回傳 (值, 是否命中)。"""
        hit, value = self.get(key)
        if hit:
            return value, True
        full_key = self._full_key(key)
        with self._lock:
            key_lock = self._key_locks.setdefault(full_key, threading.Lock())
        try:
            with key_lock:
                hit, value = self.get(key)
                if hit:
                    return value, True
                value = compute()
                self.set(key, value, ttl_seconds)
                return value, False
        except Exception:
            # 失敗沒有快取值：這個 key lock 若沒人在用（沒有其他執行緒拿著）就清掉，不讓失敗的 key 永久留下 lock
            with self._lock:
                if (full_key not in self._data and self._key_locks.get(full_key) is key_lock
                        and not key_lock.locked()):
                    del self._key_locks[full_key]
            raise


CACHE = TTLCache("discord_ai")


def sweep_expired_caches() -> int:
    """11-19：清掉所有 TTLCache 已過期的資料；回傳總共清掉幾筆。單一快取出錯就跳過，不影響其他快取。"""
    total = 0
    for cache in list(_ALL_TTL_CACHES):
        try:
            total += cache.sweep_expired()
        except Exception:
            continue
    return total

_TOOL_CONTEXT = threading.local()


def _mark_cache(hit: bool) -> None:
    """記錄目前 Tool 是否命中快取，供 Debug 模式顯示。"""
    hits = getattr(_TOOL_CONTEXT, "cache_events", None)
    if hits is not None:
        hits.append(bool(hit))


def _cached(key: str, ttl_seconds: float, compute: Callable[[], Any]) -> Any:
    value, hit = CACHE.get_or_compute(key, ttl_seconds, compute)
    _mark_cache(hit)
    return value


def _num(value: Any, digits: int = 2) -> Optional[float]:
    """轉成 JSON 可序列化的數字；NaN / inf / 無法轉換回傳 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, digits)


def _pct(numerator: Any, denominator: Any, digits: int = 2) -> Optional[float]:
    num = _num(numerator, 10)
    den = _num(denominator, 10)
    if num is None or den is None or den == 0:
        return None
    return round((num / den - 1) * 100, digits)


def _fmt_date(value: Any) -> str:
    """統一日期輸出為 YYYY/MM/DD。"""
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return ""
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return str(value)
    if pd.isna(ts):
        return ""
    return ts.strftime("%Y/%m/%d")


def _taipei_now() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=8)


def _clean_cell(value: Any) -> str:
    """Google Sheet 儲存格：去掉前導單引號與前後空白。"""
    text = str(value if value is not None else "").strip()
    if text.startswith("'"):
        text = text[1:].strip()
    return text


def _truncate(text: Any, limit: int = TEXT_CELL_MAX_CHARS) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: max(0, limit - 1)] + "…"


def _truncate_sentences(text: Any, limit: int) -> str:
    """長文截斷時停在句號、分號或換行，不把句子或數字切一半；找不到斷點才硬切並加「…」。"""
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    head = s[:limit]
    cut = max(head.rfind(mark) for mark in ("。", "！", "？", "；", "\n"))
    if cut >= limit * 0.5:
        return head[: cut + 1].strip()
    return head.rstrip() + "…"


def turn_phrase(turn: str, day: Optional[int]) -> str:
    """均線轉向的時間用語：1＝明天、2＝後天、其餘「第 N 個交易日起」（09-30：「3 個交易日後」會被讀成第 4 天）。"""
    if not turn or not day:
        return ""
    when = {1: "明天起", 2: "後天起"}.get(int(day), f"第 {int(day)} 個交易日起")
    return f"{when}{turn}"


def _money_text(value: Any) -> str:
    """沿用主程式 fmt_money 的「萬／億」金額格式。"""
    number = _num(value, 4)
    if number is None:
        return "-"
    return core().fmt_money(number)


def _normalize_branch(value: Any) -> str:
    return core().normalize_branch_name(str(value or ""))


# ============================================================
# Tool 執行結果
# ============================================================

@dataclass
class ToolResult:
    """單一 Tool 的執行結果；失敗時保留中文說明，不讓整個問答中斷。"""

    name: str
    ok: bool
    data: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    user_message: str = ""
    elapsed: float = 0.0
    cache_hits: int = 0
    cache_misses: int = 0

    def to_payload(self) -> Dict[str, Any]:
        """轉成交給 Gemini 的精簡結構。"""
        if self.ok:
            return self.data
        return {"available": False, "reason": self.user_message or "資料取得失敗"}


_TOOL_FAILURE_MESSAGES = {
    "get_stock_overview": "目前股價資料取得失敗",
    "get_technical_analysis": "目前股價／技術指標資料取得失敗",
    "get_volume_profile": "目前大量區資料取得失敗",
    "get_futures_positions": "台指期未平倉資料取得失敗",
    "get_institutional_flow": "目前三大法人資料取得失敗",
    "get_market_institutional": "目前全市場三大法人資料取得失敗",
    "get_market_margin": "目前大盤／櫃買融資資料取得失敗",
    "get_stock_margin": "目前個股融資資料取得失敗",
    "get_retail_futures": "目前散戶多空比資料取得失敗",
    "get_index_contribution": "指數貢獻點數：所有成分股依權重 × 漲跌排序的拉升榜與拖累榜（非漲幅排名）",
    "get_market_breadth": "盤面廣度資料取得失敗",
    "get_index_contribution": "指數貢獻點數計算失敗",
    "get_warrant_branch": "目前權證分點資料取得失敗",
    "get_high_winrate_branches_buying": "目前高勝率分點資料取得失敗",
    "get_branch_performance": "歷史分點統計目前無法取得",
    "get_branch_recent_trades": "分點近期買賣資料目前無法取得",
    "get_branch_stock_history": "分點歷史事件資料目前無法取得",
    "get_recent_news": "目前新聞資料取得失敗",
    "get_branch_winrate_rank": "近10日分點勝率排行目前無法取得",
    "query_google_sheet": "資料查詢失敗",
}


_INTERNAL_WORDS = ("Sheet", "sheet", "工作表", "試算表", "GCP", "FinMind", "富果", "Fugle", "MoneyDJ", "gspread")


def _public_detail(exc: Exception) -> str:
    """錯誤原因可以給使用者看才附上（例如找不到分點）；含系統或資料供應商名稱的內部訊息一律不顯示。"""
    text = str(exc).strip()
    return "" if not text or any(word in text for word in _INTERNAL_WORDS) else text


def run_tool(name: str, kwargs: Dict[str, Any], cancel_event: Optional[threading.Event] = None) -> ToolResult:
    """執行指定 Tool，統一計時、快取統計與錯誤處理。"""
    function = TOOL_REGISTRY.get(name)
    if function is None:
        return ToolResult(name=name, ok=False, error="unknown tool", user_message=f"不支援的查詢：{name}")
    started = time.perf_counter()
    _TOOL_CONTEXT.cache_events = []
    call_kwargs = dict(kwargs or {})
    if name in _CANCELLABLE_TOOLS and cancel_event is not None:
        call_kwargs["cancel_event"] = cancel_event
    try:
        data = function(**call_kwargs)
        ok = True
        error = ""
        user_message = ""
    except SheetUnavailableError as exc:
        data, ok, error = {}, False, str(exc)
        user_message = _TOOL_FAILURE_MESSAGES.get(name, "資料取得失敗")
        print(f"⚠️ Discord AI Tool 失敗：{name}｜Google Sheet｜{exc}")
    except ToolDataError as exc:
        data, ok, error = {}, False, str(exc)
        detail = _public_detail(exc)
        user_message = _TOOL_FAILURE_MESSAGES.get(name, "資料取得失敗") + (f"（{detail}）" if detail else "")
        print(f"⚠️ Discord AI Tool 失敗：{name}｜{exc}")
    except Exception as exc:  # 既有函式可能丟出 requests / gspread / pandas 等各種例外
        data, ok = {}, False
        error = f"{type(exc).__name__}: {exc}"
        user_message = _TOOL_FAILURE_MESSAGES.get(name, "資料取得失敗")
        print(f"⚠️ Discord AI Tool 例外：{name}｜{error}")
    events = list(getattr(_TOOL_CONTEXT, "cache_events", []) or [])
    _TOOL_CONTEXT.cache_events = None
    return ToolResult(
        name=name,
        ok=ok,
        data=data if isinstance(data, dict) else {"value": data},
        error=error,
        user_message=user_message,
        elapsed=time.perf_counter() - started,
        cache_hits=sum(1 for hit in events if hit),
        cache_misses=sum(1 for hit in events if not hit),
    )


# ============================================================
# 股票代號／名稱與分點名稱辨識資料
# ============================================================

def emerging_codes_from_info(info) -> set:
    """10-25：FinMind 股票清單同一檔會有多列（轉板前後各一列，例：7711 永擎 2025-11-19 由興櫃轉上市）。
    每檔只看最新一列；沒有日期欄時，只要有上市／上櫃紀錄就不算興櫃。"""
    if info is None or info.empty or "type" not in info.columns or "stock_id" not in info.columns:
        return set()
    frame = info.copy()
    frame["stock_id"] = frame["stock_id"].astype(str).str.strip()
    frame["type"] = frame["type"].astype(str).str.strip()
    if "date" in frame.columns:
        frame["_d"] = pd.to_datetime(frame["date"], errors="coerce")
        frame = frame.sort_values("_d", na_position="first").drop_duplicates("stock_id", keep="last")
        return set(frame.loc[frame["type"] == "emerging", "stock_id"])
    listed = set(frame.loc[frame["type"].isin(["twse", "tpex"]), "stock_id"])
    return set(frame.loc[frame["type"] == "emerging", "stock_id"]) - listed


def get_emerging_codes() -> set:
    """10-16：興櫃股票代號（FinMind 股票清單 type=emerging）。興櫃沒有公開的券商分點進出，籌碼題不去抓。"""
    def build():
        return emerging_codes_from_info(core()._finmind_load_stock_info())
    try:
        return _cached("emerging_codes_v2", TTL_REFERENCE_SECONDS, build)   # 10-25：v2＝每檔只看最新一列
    except Exception:
        return set()


def get_stock_name_map() -> Dict[str, str]:
    """股票代號 → 名稱：TWSE／TPEx 官方基本資料為主，FinMind 股票清單補上 ETF 等其餘代號。"""
    return _cached("stock_name_map", TTL_REFERENCE_SECONDS, _build_stock_name_map)


def _build_stock_name_map() -> Dict[str, str]:
    kf = core()
    mapping: Dict[str, str] = {}
    try:
        mapping.update({str(k): str(v) for k, v in kf._official_stock_name_map().items() if k and v})
    except Exception as exc:  # 官方 OpenAPI 失敗時仍可使用 FinMind 清單
        print(f"⚠️ Discord AI 官方股票名冊讀取失敗：{type(exc).__name__}: {exc}")
    try:
        info = kf._finmind_load_stock_info()
        if info is not None and not info.empty and {"stock_id", "stock_name"}.issubset(info.columns):
            for code, name in zip(info["stock_id"].astype(str), info["stock_name"].astype(str)):
                key = kf._normalize_stock_name_code_key(code)
                if key and name and key not in mapping:
                    mapping[key] = name.strip()
    except Exception as exc:  # FinMind token 缺少或 API 失敗
        print(f"⚠️ Discord AI FinMind 股票清單讀取失敗：{type(exc).__name__}: {exc}")
    if not mapping:
        raise ToolDataError("股票名冊暫時無法取得")
    return mapping


def resolve_stock_name(stock_code: str) -> str:
    """查股票名稱；名冊沒有時改用主程式單檔官方查詢。"""
    kf = core()
    code = kf._normalize_stock_name_code_key(stock_code)
    try:
        name = get_stock_name_map().get(code, "")
    except ToolDataError:
        name = ""
    if name:
        return name
    hit, cached = CACHE.get(f"stock_name_{code}")
    if hit:
        return cached
    try:
        name = str(kf.get_tw_stock_name(code) or "")
    except Exception as exc:
        raise ToolDataError(f"查不到股票代號 {code}") from exc
    CACHE.set(f"stock_name_{code}", name, TTL_REFERENCE_SECONDS)
    return name


_KNOWN_BRANCHES_SNAPSHOT: Dict[str, str] = {}


def get_cached_known_branches() -> Dict[str, str]:
    """權限檢查只讀最後成功的名冊，不因 TTL 到期觸發 Google Sheet。"""
    return dict(_KNOWN_BRANCHES_SNAPSHOT)


def get_known_branches() -> Dict[str, str]:
    """已知分點別名 → 正式分點名稱（皆已 normalize_branch_name）。

    來源：週報使用的勝率統計、回測的近10日分點明細與股票ABCDE查詢資料。
    任一來源失敗只略過該來源；三個來源全部失敗時只快取 2 分鐘，避免 Sheet 暫時斷線後 6 小時都認不出分點。
    """
    global _KNOWN_BRANCHES_SNAPSHOT
    hit, cached = CACHE.get("known_branches")
    _mark_cache(hit)
    if hit:
        _KNOWN_BRANCHES_SNAPSHOT = dict(cached)
        return cached

    aliases, sheet_sources_ok = _build_known_branches()
    _store_known_branches(aliases, sheet_sources_ok)
    return aliases


def _store_known_branches(aliases: Dict[str, str], sheet_sources_ok: int) -> None:
    global _KNOWN_BRANCHES_SNAPSHOT
    # Sheet 全部讀取失敗時只快取 5 分鐘，之後重試；官方名冊部分仍可正常辨識分點。
    CACHE.set("known_branches", aliases, TTL_BRANCH_PERF_SECONDS if sheet_sources_ok else 300)
    if aliases:
        _KNOWN_BRANCHES_SNAPSHOT = dict(aliases)


def _build_known_branches() -> Tuple[Dict[str, str], int]:
    kf = core()
    aliases: Dict[str, str] = {}

    def add(branch: Any, display: Any = "") -> None:
        canonical = kf.normalize_branch_name(str(branch or ""))
        if not canonical or canonical in ("未知分點",):
            return
        aliases.setdefault(canonical, canonical)
        display_norm = kf.normalize_branch_name(str(display or ""))
        if display_norm:
            aliases.setdefault(display_norm, canonical)

    sheet_sources_ok = 0
    try:
        perf = _read_branch_perf_df()
        for _, row in perf.iterrows():
            add(row.get("branch", ""), row.get("branch_display", ""))
        sheet_sources_ok += 1
    except Exception as exc:
        print(f"⚠️ Discord AI 分點清單（勝率統計）讀取失敗：{type(exc).__name__}: {exc}")
    for title in ("快取_近10日分點買賣明細", "股票ABCDE查詢資料"):
        try:
            table = read_sheet_table(title)["df"]
            if "分點" in table.columns:
                names = table.get("分點名稱", pd.Series([""] * len(table)))
                for branch, display in set(zip(table["分點"], names)):
                    add(branch, display)
            sheet_sources_ok += 1
        except Exception as exc:
            print(f"⚠️ Discord AI 分點清單（{title}）讀取失敗：{type(exc).__name__}: {exc}")
    # 官方證券商分點名冊（repo 內 securities_trader_seed.csv.gz，不依賴 Google Sheet）。
    # 只收「券商-分點」層級；總公司簡稱（例如「永豐金」）與股票名稱容易撞名，不列入。
    seed_count = 0
    try:
        for name in kf._load_trader_name_map().values():
            if "-" in str(name) and len(kf.normalize_branch_name(name)) >= 3:
                add(name)
                seed_count += 1
    except Exception as exc:
        print(f"⚠️ Discord AI 官方分點名冊讀取失敗：{type(exc).__name__}: {exc}")
    print(f"📋 Discord AI 分點清單：{len(set(aliases.values())):,} 個分點｜Google Sheet 來源成功 {sheet_sources_ok}/3｜官方名冊 {seed_count:,} 筆")
    return aliases, sheet_sources_ok


# 試算表版本：回測更新 Google Sheet（或手動修正事件）後，本週精選排名、權證分點、勝率要跟著更新，
# 不能等 30 分鐘～6 小時的快取自然過期。背景每 3 分鐘讀一次試算表最後更新時間（1 次輕量 metadata 請求）；
# 新版本要「連續兩次都一樣」才算寫完（回測會連續寫好幾張表，寫到一半不要去讀），才清掉由 Sheet 算出來的快取。
SHEET_CACHE_PREFIXES = ("sheet_", "abcde_event_rows", "branch_event_perf_", "known_branches")
_SHEET_VERSION: Dict[str, str] = {"current": "", "pending": ""}
SHEET_CHANGE_LISTENERS: List[Callable[[], None]] = []


def check_sheet_version(version: Optional[str] = None) -> bool:
    """回傳 True＝試算表確定有新版本、已清掉 Sheet 相關快取（呼叫端接著在背景預載）。"""
    if version is None:
        version = _spreadsheet_last_updated(_open_main_spreadsheet())
    if not version:
        return False
    state = _SHEET_VERSION
    if not state["current"]:
        state["current"] = version               # 開機第一次：只記下來
        return False
    if version == state["current"]:
        state["pending"] = ""
        return False
    if version != state["pending"]:
        state["pending"] = version               # 剛變：等下一次確認寫完
        return False
    state["current"], state["pending"] = version, ""
    removed = CACHE.invalidate(SHEET_CACHE_PREFIXES)
    for listener in list(SHEET_CHANGE_LISTENERS):
        try:
            listener()
        except Exception as exc:
            print(f"⚠️ 試算表更新通知失敗｜{type(exc).__name__}: {exc}", flush=True)
    print(f"🔄 試算表已更新（{version}）：清掉 {removed} 筆 Sheet 快取，背景重新載入", flush=True)
    return True


def preload_sheet_data() -> None:
    """試算表更新後在背景先讀好常用的表（事件表、勝率統計、分點名冊），會員下一題不用等。"""
    try:
        prefetch_sheet_tables(HOT_SHEETS, force=True)
    except Exception as exc:
        print(f"⚠️ 工作表預載略過｜{type(exc).__name__}: {exc}", flush=True)
    for loader in (load_abcde_event_rows, read_branch_event_performance, get_known_branches):
        try:
            loader()
        except Exception as exc:
            print(f"⚠️ 試算表預載略過｜{getattr(loader, '__name__', loader)}｜{type(exc).__name__}: {exc}", flush=True)


def refresh_reference_caches(ahead_seconds: float = 3600) -> List[str]:
    """快到期（剩不到 ahead_seconds）的股票名冊、分點名冊先在背景重建：會員不會剛好碰到過期、自己等幾秒重建。
    重建失敗保留舊值（舊值到期前還能用）。回傳這次更新了哪些。"""
    done = []
    if 0 < CACHE.remaining("stock_name_map") < ahead_seconds:
        try:
            CACHE.set("stock_name_map", _build_stock_name_map(), TTL_REFERENCE_SECONDS)
            done.append("股票名冊")
        except Exception as exc:
            print(f"⚠️ 股票名冊背景更新失敗（沿用舊的）｜{type(exc).__name__}: {exc}", flush=True)
    if 0 < CACHE.remaining("known_branches") < min(ahead_seconds, TTL_BRANCH_PERF_SECONDS / 2):
        try:
            aliases, ok = _build_known_branches()
            if ok:
                _store_known_branches(aliases, ok)
                done.append("分點名冊")
        except Exception as exc:
            print(f"⚠️ 分點名冊背景更新失敗（沿用舊的）｜{type(exc).__name__}: {exc}", flush=True)
    return done
    return aliases


def suggest_branches(text: str, limit: int = 5) -> List[str]:
    """分點名稱模糊比對候選。"""
    target = _normalize_branch(text)
    if not target:
        return []
    known = get_known_branches()
    canonical_names = sorted(set(known.values()))
    contains = [name for name in canonical_names if target in name or name in target]
    close = difflib.get_close_matches(target, list(known.keys()), n=limit, cutoff=0.6)
    out: List[str] = []
    for name in contains + [known[c] for c in close]:
        if name not in out:
            out.append(name)
    return out[:limit]


def resolve_branch(text: str) -> Tuple[str, List[str]]:
    """回傳 (正式分點名稱, 候選清單)。唯一命中才回傳正式名稱。"""
    target = _normalize_branch(text)
    if not target:
        return "", []
    known = get_known_branches()
    if target in known:
        return known[target], []
    candidates = suggest_branches(target)
    if len(candidates) == 1:
        return candidates[0], []
    return "", candidates


# ============================================================
# Google Sheet 唯讀查詢層
# ============================================================

AMOUNT_CLASS_SHEETS = {
    "A": "A_基礎買超",
    "B": "B_明顯買超",
    "C": "C_強勢買超",
    "D": "D_大額布局",
    "E": "E_超大額布局",
}

EVENT_TYPE_LABELS = {
    "A": "A-基礎買超",
    "B": "B-明顯買超",
    "C": "C-強勢買超",
    "D": "D-大額布局",
    "E": "E-超大額布局",
}

# 允許 AI 查詢的工作表白名單。刻意排除大型工作表（例如 13,000 列以上的 TOP15 部位明細）
# 與純快取／狀態表，避免單次問答讀取過量資料。
SHEET_REGISTRY: Dict[str, str] = {
    "勝率統計": "每個分點的 A/B/C/D/E 事件與全部合併勝率、加權報酬、平均持有天數（分段式表格）",
    "股票ABCDE查詢資料": "每筆 ABCDE 大額買進事件（分點 × 標的股），含事件日、目前狀態、結果、出清獲利%、持有天數",
    "快取_近10日分點買賣明細": "追蹤分點近10日在各標的股的權證買賣超、淨額、報酬與判定",
    "快取_近10日分點勝率排行": "追蹤分點近10日勝率排行與主要交易標的",
    "券商查詢資料": "各分點累積淨買進標的排行與最近買進日",
    "近兩月買賣金額排行": "近兩月權證淨買進金額最高的標的與買進分點",
    "快取_近7日權證分點共識TOP15": "精選分點近7日共識買賣超權證 TOP15",
    "快取_TOP15共識淨買超": "近40日分點共識淨買超 TOP15 標的與型態",
    "快取_TOP15部位明細": "TOP15 分點×標的逐檔權證部位（事件日、原始成本、剩餘股數）；歷史庫落後時補最新事件",
    "每日賣出明細": "分點每日權證賣出（減碼／出清）明細與報酬率",
    **{title: f"{letter} 類事件明細（{EVENT_TYPE_LABELS[letter]}）" for letter, title in AMOUNT_CLASS_SHEETS.items()},
}

_BLOCK_TABLE_SHEETS = {"勝率統計"}
_HEADER_HINTS = ("分點", "標的股", "事件日", "排名", "統計日期", "事件類型", "日期", "權證代號")
_STOCK_COLUMNS = ("標的股", "股票代號")
_STOCK_NAME_COLUMNS = ("標的名稱",)
_BRANCH_COLUMNS = ("分點", "分點名稱")
_EVENT_COLUMNS = ("事件代碼", "事件類型", "事件")
_DATE_COLUMNS = ("事件日", "日期", "統計日期", "最近買進日", "最後筆日期")
_DROP_COLUMN_SUFFIXES = ("_JSON",)
_DROP_COLUMNS = {"run_id"}


def _open_main_spreadsheet():
    """開啟週報與回測共用的主試算表（沿用主程式 _open_gsheet 的授權與連線快取）。"""
    kf = core()
    sh = kf._open_gsheet()
    if sh is None:
        raise SheetUnavailableError("Google Sheet 無法連線，請確認 GCP_SERVICE_KEY 與試算表權限")
    return sh


def _spreadsheet_last_updated(sh) -> str:
    """盡量取得試算表最後更新時間；gspread 版本不支援時回傳空字串。"""
    for attr in ("get_lastUpdateTime", "lastUpdateTime"):
        try:
            value = getattr(sh, attr)
            value = value() if callable(value) else value
        except Exception as exc:  # Drive metadata 權限不足時不影響查詢
            print(f"ℹ️ Discord AI 無法取得試算表更新時間：{type(exc).__name__}: {exc}")
            return ""
        if value:
            try:
                ts = pd.Timestamp(value)
                if ts.tzinfo is not None:
                    ts = ts.tz_convert("Asia/Taipei")
                return ts.strftime("%Y/%m/%d %H:%M")
            except (TypeError, ValueError):
                return str(value)
    return ""


def _detect_header_row(values: List[List[str]]) -> int:
    """前 6 列內命中最多已知欄位名稱的列視為表頭。"""
    best_idx, best_score = -1, 0
    for idx, row in enumerate(values[:6]):
        cells = {_clean_cell(c) for c in row}
        score = sum(1 for hint in _HEADER_HINTS if hint in cells)
        if score > best_score:
            best_idx, best_score = idx, score
    return best_idx if best_score >= 2 else -1


def _values_to_frame(values: List[List[str]], header_idx: int) -> pd.DataFrame:
    header = [_clean_cell(c) for c in values[header_idx]]
    columns: List[str] = []
    seen: Dict[str, int] = {}
    for idx, name in enumerate(header):
        base = name or f"欄{idx + 1}"
        count = seen.get(base, 0)
        seen[base] = count + 1
        columns.append(base if count == 0 else f"{base}_{count + 1}")
    rows = []
    for raw in values[header_idx + 1:]:
        row = [_clean_cell(c) for c in raw]
        if not any(row):
            continue
        row = (row + [""] * len(columns))[: len(columns)]
        rows.append(row)
    return pd.DataFrame(rows, columns=columns)


def _block_table_to_frame(values: List[List[str]]) -> pd.DataFrame:
    """勝率統計這類「每個分點區塊重複表頭」的表格攤平成一張表。"""
    header: Optional[List[str]] = None
    rows: List[Dict[str, str]] = []
    for raw in values:
        row = [_clean_cell(c) for c in raw]
        if not any(row):
            continue
        if "分點" in row and "事件類型" in row:
            header = row
            continue
        if header is None or row[0].startswith("分點："):
            continue
        record = {name: (row[i] if i < len(row) else "") for i, name in enumerate(header) if name}
        if record.get("分點"):
            rows.append(record)
    return pd.DataFrame(rows)


def read_sheet_table(title: str) -> Dict[str, Any]:
    """讀取白名單工作表並快取；回傳 {df, loaded_at, sheet_updated_at}。"""
    if title not in SHEET_REGISTRY:
        raise ToolDataError(f"工作表不在允許查詢清單：{title}")

    def build() -> Dict[str, Any]:
        sh = _open_main_spreadsheet()
        started = time.perf_counter()
        try:
            ws = sh.worksheet(title)
            values = ws.get_all_values()
            record_api_event("GoogleSheet", status=200, latency=time.perf_counter() - started)
        except Exception as exc:
            record_api_event("GoogleSheet", status=500, latency=time.perf_counter() - started)
            raise SheetUnavailableError(f"工作表「{title}」讀取失敗：{type(exc).__name__}") from exc
        return _sheet_table(title, values, _spreadsheet_last_updated(sh))

    return _cached(f"sheet_{title}", TTL_SHEET_SECONDS, build)


def _sheet_table(title: str, values: List[List[str]], updated: str) -> Dict[str, Any]:
    if title in _BLOCK_TABLE_SHEETS:
        df = _block_table_to_frame(values)
    else:
        header_idx = _detect_header_row(values)
        df = _values_to_frame(values, header_idx) if header_idx >= 0 else pd.DataFrame()
    print(f"📥 Discord AI 讀取工作表：{title}｜{len(df):,} 列")
    return {"df": df, "loaded_at": _taipei_now().strftime("%Y/%m/%d %H:%M"), "sheet_updated_at": updated}


# 常用工作表：一次 batch 讀完（1 個請求取代 9 個；實測 5 張事件表＋賣出明細 5.2 秒 → 1.4 秒，內容相同）
HOT_SHEETS = (tuple(AMOUNT_CLASS_SHEETS.values()) +
              ("每日賣出明細", "勝率統計", "快取_近10日分點買賣明細", "股票ABCDE查詢資料"))
SHEET_WARM_AHEAD_SECONDS = 300


def prefetch_sheet_tables(titles: Sequence[str], force: bool = False) -> int:
    """把還沒快取（force＝全部）的工作表用一次 batch 讀好放進快取；失敗就算了（之後照舊逐張讀）。回傳讀了幾張。"""
    titles = [t for t in dict.fromkeys(titles) if t in SHEET_REGISTRY and (force or not CACHE.get(f"sheet_{t}")[0])]
    if not titles:
        return 0
    sh = _open_main_spreadsheet()
    started = time.perf_counter()
    try:
        result = sh.values_batch_get([f"'{t}'" for t in titles])
        record_api_event("GoogleSheet", status=200, latency=time.perf_counter() - started)
    except Exception as exc:
        record_api_event("GoogleSheet", status=500, latency=time.perf_counter() - started)
        print(f"⚠️ 工作表批次讀取失敗，改逐張讀取｜{type(exc).__name__}: {exc}", flush=True)
        return 0
    ranges = result.get("valueRanges") or []
    if len(ranges) != len(titles):
        return 0
    updated = _spreadsheet_last_updated(sh)
    for title, block in zip(titles, ranges):
        values = block.get("values") or []
        width = max((len(r) for r in values), default=0)
        values = [list(r) + [""] * (width - len(r)) for r in values]      # 和 get_all_values 一樣補齊欄位
        CACHE.set(f"sheet_{title}", _sheet_table(title, values, updated), TTL_SHEET_SECONDS)
    return len(titles)


def keep_sheets_warm() -> int:
    """常用工作表快到期（剩不到 5 分鐘）或還沒讀過時，背景先整批重讀；會員不用等 Google Sheet。"""
    remaining = [CACHE.remaining(f"sheet_{t}") for t in HOT_SHEETS]
    if min(remaining) >= SHEET_WARM_AHEAD_SECONDS:
        return 0
    return prefetch_sheet_tables(HOT_SHEETS, force=True)


def _first_column(df: pd.DataFrame, candidates: Tuple[str, ...]) -> str:
    for name in candidates:
        if name in df.columns:
            return name
    return ""


def _event_letter(value: Any) -> str:
    """事件類型字串 → 單一 A~E 代碼；無法判斷時回傳空字串。"""
    text = _clean_cell(value).upper()
    match = re.match(r"^([A-E])(?:$|[-_\s])", text)
    return match.group(1) if match else ""


def _event_key(value: Any) -> str:
    """事件類型字串 → 正規化事件 key。

    支援單一事件（A～E）與 Sheet 內既有的複合事件（例如 A+C、A/C、A、C、A+C+E）。
    「全部」類列正規化為 ``overall``。這個函式只負責讀取 Sheet 已存在的統計名稱，
    不自行創造複合事件。
    """
    text = _clean_cell(value).upper().replace('＋', '+')
    if text.startswith('全部'):
        return 'overall'
    # 先抓獨立的 A～E 字母；避免把一般英文單字中的字母誤判成事件。
    letters = re.findall(r'(?<![A-Z])([A-E])(?![A-Z])', text)
    if not letters:
        single = _event_letter(text)
        return single
    # 複合事件一律依 A→E 排序，讓 Sheet 寫 C+A、A/C 或 A＋C 都能匹配同一個 A+C key。
    unique = set(letters)
    ordered = [code for code in EVENT_CODES if code in unique]
    return '+'.join(ordered)


def _parse_sheet_date(value: Any) -> Optional[pd.Timestamp]:
    parsed = core().parse_date(_clean_cell(value))
    return pd.Timestamp(parsed).normalize() if parsed else None


def _compact_row(row: pd.Series, columns: List[str]) -> Dict[str, str]:
    return {col: _truncate(row.get(col, "")) for col in columns}


def query_google_sheet(
    worksheet: str,
    stock_code: str = "",
    stock_name: str = "",
    branch: str = "",
    event_type: str = "",
    date_start: str = "",
    date_end: str = "",
    columns: Optional[List[str]] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """唯讀、條件式查詢白名單工作表，只回傳篩選後的少量資料列。

    必須至少提供一個篩選條件（股票、分點、事件或日期），避免整張表被送出。
    日期欄存在時由新到舊排序；最多回傳 100 列。
    """
    kf = core()
    if not any([stock_code, stock_name, branch, event_type, date_start, date_end]):
        raise ToolDataError("Google Sheet 查詢必須指定至少一個篩選條件")
    table = read_sheet_table(worksheet)
    df = table["df"]
    if df.empty:
        return {
            "worksheet": worksheet,
            "matched_rows": 0,
            "returned_rows": 0,
            "rows": [],
            "sheet_updated_at": table["sheet_updated_at"],
        }

    mask = pd.Series(True, index=df.index)
    applied: Dict[str, str] = {}
    if stock_code:
        col = _first_column(df, _STOCK_COLUMNS)
        if not col:
            raise ToolDataError(f"工作表「{worksheet}」沒有股票欄位")
        code = kf._normalize_stock_name_code_key(stock_code)
        mask &= df[col].map(kf._normalize_stock_name_code_key) == code
        applied["stock_code"] = code
    if stock_name:
        col = _first_column(df, _STOCK_NAME_COLUMNS)
        if col:
            mask &= df[col].astype(str).str.strip() == str(stock_name).strip()
            applied["stock_name"] = str(stock_name).strip()
        elif "stock_code" not in applied:
            # 只給名稱、表上卻沒有名稱欄：不能悄悄回傳沒篩選的整張表
            raise ToolDataError(f"工作表「{worksheet}」沒有股票名稱欄位，無法依名稱篩選")
    if branch:
        cols = [c for c in _BRANCH_COLUMNS if c in df.columns]
        if not cols:
            raise ToolDataError(f"工作表「{worksheet}」沒有分點欄位")
        target = kf.normalize_branch_name(branch)
        branch_mask = pd.Series(False, index=df.index)
        for col in cols:
            branch_mask |= df[col].map(kf.normalize_branch_name) == target
        mask &= branch_mask
        applied["branch"] = target
    if event_type:
        letter = _event_letter(event_type)
        col = _first_column(df, _EVENT_COLUMNS)
        if not letter:
            raise ToolDataError(f"看不懂事件類型「{event_type}」（應為 A～E）")
        if not col:
            raise ToolDataError(f"工作表「{worksheet}」沒有事件欄位，無法依事件篩選")
        mask &= df[col].map(_event_letter) == letter
        applied["event_type"] = letter

    date_col = _first_column(df, _DATE_COLUMNS)
    if (date_start or date_end) and not date_col:
        raise ToolDataError(f"工作表「{worksheet}」找不到日期欄位，無法依日期篩選")
    work = df[mask].copy()
    if date_col and not work.empty:
        work["_date"] = work[date_col].map(_parse_sheet_date)
        start_ts = _parse_sheet_date(date_start) if date_start else None
        end_ts = _parse_sheet_date(date_end) if date_end else None
        if (date_start and start_ts is None) or (date_end and end_ts is None):
            raise ToolDataError(f"看不懂查詢日期：{date_start or ''}～{date_end or ''}")
        if start_ts is not None:
            work = work[work["_date"].notna() & (work["_date"] >= start_ts)]
            applied["date_start"] = _fmt_date(start_ts)
        if end_ts is not None:
            work = work[work["_date"].notna() & (work["_date"] <= end_ts)]
            applied["date_end"] = _fmt_date(end_ts)
        work = work.sort_values("_date", ascending=False, na_position="last")

    usable_columns = [
        c for c in df.columns
        if c not in _DROP_COLUMNS and not c.endswith(_DROP_COLUMN_SUFFIXES)
    ]
    if columns:
        selected = [c for c in columns if c in usable_columns]
        usable_columns = selected or usable_columns
    limit = max(1, min(int(limit or 50), SHEET_QUERY_MAX_ROWS))
    rows = [_compact_row(row, usable_columns) for _, row in work.head(limit).iterrows()]
    return {
        "worksheet": worksheet,
        "filters": applied,
        "date_column": date_col,
        "matched_rows": int(len(work)),
        "returned_rows": len(rows),
        "truncated": bool(len(work) > limit),
        "rows": rows,
        "sheet_updated_at": table["sheet_updated_at"],
    }


def get_available_sheet_metadata() -> Dict[str, Any]:
    """列出可查詢的工作表、用途與欄位名稱（只讀前 6 列，不讀資料列）。"""

    def build() -> Dict[str, Any]:
        sh = _open_main_spreadsheet()
        try:
            existing = {ws.title: ws for ws in sh.worksheets()}
        except Exception as exc:
            raise SheetUnavailableError(f"工作表清單讀取失敗：{type(exc).__name__}") from exc
        sheets = []
        for title, description in SHEET_REGISTRY.items():
            ws = existing.get(title)
            if ws is None:
                continue
            columns: List[str] = []
            try:
                head = ws.get_values("1:6")
                if title in _BLOCK_TABLE_SHEETS:
                    header = next((r for r in head if "分點" in r and "事件類型" in r), [])
                else:
                    idx = _detect_header_row(head)
                    header = head[idx] if idx >= 0 else []
                columns = [
                    _clean_cell(c) for c in header
                    if _clean_cell(c) and _clean_cell(c) not in _DROP_COLUMNS
                    and not _clean_cell(c).endswith(_DROP_COLUMN_SUFFIXES)
                ]
            except Exception as exc:
                print(f"⚠️ Discord AI 工作表欄位讀取失敗：{title}｜{type(exc).__name__}: {exc}")
            sheets.append({"worksheet": title, "description": description, "columns": columns})
        return {"sheets": sheets, "sheet_updated_at": _spreadsheet_last_updated(sh)}

    return _cached("sheet_metadata", TTL_BRANCH_PERF_SECONDS, build)


# ============================================================
# 價格資料（Tool 1～3 共用，同一檔股票 10 分鐘內只抓一次）
# ============================================================

# ------------------------------------------------------------
# 富果（Fugle）行情：盤中用即時報價補上「今天這一根」；FinMind 日K抓不到時改用富果日K，K 線不留白。
# 需要 Railway 變數 FUGLE_API_KEY；沒設定就完全照舊只用 FinMind。
# ------------------------------------------------------------
FUGLE_API_KEY = os.getenv("FUGLE_API_KEY", "").strip()
# 備援金鑰：主鑰額度用盡（429）或被拒（401/403）時自動換下一支，換完一輪才放棄。
FUGLE_API_KEYS = [k for k in (os.getenv(name, "").strip() for name in
                              ("FUGLE_API_KEY", "FUGLE_API_KEY_2", "FUGLE_API_KEY_3")) if k]
_FUGLE_KEY_INDEX = [0]


def _fugle_key() -> str:
    return FUGLE_API_KEYS[_FUGLE_KEY_INDEX[0] % len(FUGLE_API_KEYS)] if FUGLE_API_KEYS else FUGLE_API_KEY


def _fugle_rotate_key() -> bool:
    """換下一支金鑰；只剩一支就回 False。"""
    if len(FUGLE_API_KEYS) <= 1:
        return False
    _FUGLE_KEY_INDEX[0] = (_FUGLE_KEY_INDEX[0] + 1) % len(FUGLE_API_KEYS)
    print(f"🔁 富果改用備援金鑰 #{_FUGLE_KEY_INDEX[0] + 1}", flush=True)
    return True
FUGLE_BASE_URL = "https://api.fugle.tw/marketdata/v1.0/stock"
FUGLE_TIMEOUT = _env_float("DISCORD_AI_FUGLE_TIMEOUT", 6.0)
# 預設僅收盤資料；只有通過權限驗證的 /ace 查詢可啟用即時行情。
_ADMIN_LIVE_QUOTES = contextvars.ContextVar("ace_admin_live_quotes", default=False)
CLOSED_QUOTES_ONLY = True  # 預設政策；執行時請使用 closed_quotes_only()
INTRADAY_ENABLE = os.getenv("DISCORD_AI_INTRADAY_ENABLE", "1").strip().lower() in ("1", "true", "yes", "on")


def closed_quotes_only():
    return not (_ADMIN_LIVE_QUOTES.get() and INTRADAY_ENABLE)


# 11-03（測試版 11-02 移植）：奇摩、MIS 的「今天這一根」。測試版所有題目都開；正式版先只給 /ace 管理員（stock_live 跟 preview 一起開），
# /ask 維持收盤資料，等管理員測完再下放。
_STOCK_LIVE_QUOTES = contextvars.ContextVar("ace_stock_live_quotes", default=False)
# 11-03：測試版移植過來的新功能（今日族群排行、新族群名單、新版貢獻榜、AI 欄位防線…）只在 /ace 管理員本人查詢時打開。
# 「/ace 測試 general」是模擬會員，不算；背景工作也不算。
_ACE_PREVIEW = contextvars.ContextVar("ace_preview_features", default=False)


def stock_live_quotes():
    return bool(not closed_quotes_only() or (INTRADAY_ENABLE and _STOCK_LIVE_QUOTES.get()))


def ace_preview() -> bool:
    return bool(_ACE_PREVIEW.get())


# 11-04 使用者：撐大盤／拖累大盤（新版貢獻榜、盤面結構）開放給 /ask，內容和 /ace 一樣；
# Railway 設 DISCORD_AI_MARKET_OPEN=0 可以收回只給 /ace 管理員。族群另由 discord_access.SECTOR_OPEN 控制。
MARKET_OPEN = os.getenv("DISCORD_AI_MARKET_OPEN", "1").strip().lower() not in ("0", "false", "no", "off")


def market_preview() -> bool:
    return ace_preview() or MARKET_OPEN


# 11-04 使用者（「對，這部分一樣」）：圖卡通用樣式（圖上不放「※」說明、AI 不可寫出欄位名稱、統計格負數深綠）也給 /ask；
# Railway 設 DISCORD_AI_CARD_STYLE_OPEN=0 可以收回只給 /ace 管理員。
CARD_STYLE_OPEN = os.getenv("DISCORD_AI_CARD_STYLE_OPEN", "1").strip().lower() not in ("0", "false", "no", "off")


def card_style_preview() -> bool:
    return ace_preview() or CARD_STYLE_OPEN


def set_ace_preview(on: bool) -> None:
    """Discord 入口在確認身分後設定（同一個 asyncio Task 之後畫圖、補圖都看得到）；Task 結束就跟著消失。"""
    _ACE_PREVIEW.set(bool(on))


@contextmanager
def quote_policy(*, admin_live=False, stock_live=False, preview=None):
    token = _ADMIN_LIVE_QUOTES.set(bool(admin_live))
    stock_token = _STOCK_LIVE_QUOTES.set(bool(stock_live))
    preview_token = _ACE_PREVIEW.set(bool(preview)) if preview is not None else None    # 沒指定就沿用外層
    try:
        yield
    finally:
        _ADMIN_LIVE_QUOTES.reset(token)
        _STOCK_LIVE_QUOTES.reset(stock_token)
        if preview_token is not None:
            _ACE_PREVIEW.reset(preview_token)


TTL_INTRADAY_SECONDS = _env_int("DISCORD_AI_TTL_INTRADAY_SECONDS", 60)
LIVE_PATTERN_SCORE = os.getenv("DISCORD_AI_LIVE_PATTERN_SCORE", "1").strip().lower() in ("1","true","yes","on")
MARKET_CLOSE_HHMM = (13, 30)


def taipei_now() -> datetime:
    return datetime.now(TAIPEI_TZ)


POST_CLOSE_RECHECK_MINUTES = max(15, _env_int("DISCORD_AI_POST_CLOSE_RECHECK_MINUTES", 15))
POST_CLOSE_QUERY_WINDOW_MINUTES = max(POST_CLOSE_RECHECK_MINUTES, _env_int("DISCORD_AI_POST_CLOSE_QUERY_WINDOW_MINUTES", 120))
_PROVISIONAL_CLOSE_LOCK = threading.RLock()
_PROVISIONAL_CLOSES: Dict[str, Dict[str, Any]] = {}

def intraday_session_now(now: Optional[datetime] = None) -> bool:
    """平日 08:55～收盤後查核視窗都維持短快取。

    13:30 後先視為「盤後暫定」。查核視窗預設延長到 15:30：
    - 使用者下一次再問同一股票時，短快取到期後會再向富果確認 isClose。
    - 已看過但仍未正式收盤的股票，背景每 15 分鐘最多再確認一次。
    這只針對曾被查詢的股票，不做全市場富果預抓。
    """
    if not stock_live_quotes():
        return False
    now = now or taipei_now()
    if now.weekday() >= 5:
        return False
    end_minutes = 13 * 60 + 30 + POST_CLOSE_QUERY_WINDOW_MINUTES
    minutes = now.hour * 60 + now.minute
    return 8 * 60 + 55 <= minutes <= end_minutes


def _fugle_get(path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if closed_quotes_only() and path.strip("/").startswith(("intraday/quote", "intraday/candles", "snapshot/")):
        raise ToolDataError("即時行情已停用，請使用正式收盤資料")
    kf = core()
    attempts = max(1, len(FUGLE_API_KEYS) or 1)
    last_error: Optional[Exception] = None
    for _ in range(attempts):
        _reserve_fugle_slot()                   # 每次送出（含換金鑰重試）都先預留名額
        started = time.perf_counter(); status = 0
        try:
            response = kf.get_thread_session().get(
                f"{FUGLE_BASE_URL}/{path}", params=params or {},
                headers={"X-API-KEY": _fugle_key(), "Accept": "application/json"},
                timeout=(4, FUGLE_TIMEOUT),
            )
            status = int(response.status_code)
            if status in (401, 403, 429):
                last_error = ToolDataError(f"富果 API 回應 {status}")
                if _fugle_rotate_key():
                    continue
                raise ToolDataError("富果 API 超過每分鐘呼叫上限" if status == 429 else f"富果 API 金鑰被拒（{status}）")
            response.raise_for_status()
            return response.json() or {}
        finally:
            record_api_event("Fugle", status=status, latency=time.perf_counter()-started)
    raise last_error or ToolDataError("富果 API 無可用金鑰")


def _fugle_timestamp(value: Any) -> Optional[datetime]:
    """lastUpdated 可能是毫秒或微秒的 Unix 時間。"""
    number = _num(value, 0)
    if not number:
        return None
    seconds = number / 1e6 if number > 1e14 else number / 1e3
    return datetime.fromtimestamp(seconds, TAIPEI_TZ)


def fetch_fugle_quote(stock_code: str) -> Dict[str, Any]:
    """富果盤中即時報價（intraday/quote）；還沒有成交（開盤前、試撮中）或查不到時回傳空 dict。"""
    if closed_quotes_only():
        return {}
    data = _fugle_get(f"intraday/quote/{stock_code}")
    if data.get("isTrial"):
        return {}
    close = _num(data.get("closePrice")) or _num(data.get("lastPrice"))
    day = _parse_sheet_date(data.get("date"))
    if not close or day is None:
        return {}
    open_ = _num(data.get("openPrice")) or close
    high = max(_num(data.get("highPrice")) or close, open_, close)
    low = min(_num(data.get("lowPrice")) or close, open_, close)
    updated = _fugle_timestamp(data.get("lastUpdated"))
    close_confirmed = bool(data.get("isClose"))
    # 不再用 13:30 時鐘硬判收盤；延遲收盤時只要 isClose 尚未成立，就仍屬暫定資料。
    live = not close_confirmed
    return {
        "date": pd.Timestamp(day).normalize(),
        "time": updated.strftime("%H:%M") if updated else "",
        "open": open_, "high": high, "low": low, "close": close,
        "trade_volume": _num((data.get("total") or {}).get("tradeVolume"), 0) or 0.0,
        "is_live": bool(live), "is_close_confirmed": close_confirmed,
    }


# 富果盤中報價 total.tradeVolume 的單位（固定換算，不靠成交量大小猜）：lots＝張（×1000 換成股）、shares＝股。
# 上線後看啟動 Log「富果成交量單位校正」確認；結果和預設不同時用 Railway 變數 FUGLE_QUOTE_VOLUME_UNIT 改。
FUGLE_QUOTE_VOLUME_UNIT = os.getenv("FUGLE_QUOTE_VOLUME_UNIT", "lots").strip().lower()
VOLUME_SUSPECT_HIGH_RATIO = _env_float("DISCORD_AI_VOLUME_SUSPECT_HIGH", 30.0)
VOLUME_SUSPECT_LOW_RATIO = _env_float("DISCORD_AI_VOLUME_SUSPECT_LOW", 0.001)


def _quote_volume_shares(trade_volume: float) -> float:
    """盤中累計量依設定的固定單位換成「股」。"""
    return float(trade_volume or 0) * (1 if FUGLE_QUOTE_VOLUME_UNIT in ("shares", "share", "股") else 1000)


def _volume_suspect(volume_shares: float, stock_df: pd.DataFrame) -> bool:
    """換算後和近 20 日均量差距離譜（例如 30 倍以上或千分之一以下）只標記為可疑，不拿來切換單位。"""
    recent = pd.to_numeric(stock_df["Volume"], errors="coerce").tail(20).mean()
    if not volume_shares or not recent or not math.isfinite(recent) or recent <= 0:
        return False
    ratio = volume_shares / recent
    return ratio > VOLUME_SUSPECT_HIGH_RATIO or ratio < VOLUME_SUSPECT_LOW_RATIO


def calibrate_fugle_volume_unit(stock_code: str = "2330") -> str:
    """收盤後比對同一天「盤中報價累計量」與「日K成交量（股）」，確認盤中量的單位；只寫 Log，不改設定。"""
    if not (FUGLE_API_KEYS or FUGLE_API_KEY):
        return "未設定 FUGLE_API_KEY，略過"
    if taipei_now().strftime("%H:%M") < "14:30":
        return "當天日K 14:30 後才會產生，之後重新部署才能校正"
    quote = _fugle_get(f"intraday/quote/{stock_code}")
    if not quote.get("isClose"):
        return "今天尚未收盤（或非交易日），收盤後重新部署才能校正"
    day = str(quote.get("date") or "")
    candles = _fugle_get(f"historical/candles/{stock_code}", {"from": day, "to": day, "timeframe": "D", "fields": "volume"})
    rows = candles.get("data") or []
    trade_volume = _num((quote.get("total") or {}).get("tradeVolume"), 0)
    daily_volume = _num(rows[0].get("volume"), 0) if rows else None
    if not trade_volume or not daily_volume:
        return f"{day} 資料不足，無法校正"
    ratio = daily_volume / trade_volume
    unit = "lots" if 500 <= ratio <= 2000 else "shares" if 0.5 <= ratio <= 2 else "unknown"
    verdict = "與設定一致" if unit == FUGLE_QUOTE_VOLUME_UNIT else f"與設定不同，請把 FUGLE_QUOTE_VOLUME_UNIT 設為 {unit}"
    return f"{stock_code} {day}：盤中累計量 {trade_volume:,.0f}、日K成交量 {daily_volume:,.0f} 股，比例 {ratio:,.1f} → 單位 {unit}（目前設定 {FUGLE_QUOTE_VOLUME_UNIT}，{verdict}）"


def fetch_fugle_daily(stock_code: str, calendar_days: int) -> pd.DataFrame:
    """富果日K（historical/candles，免費方案可用；日K成交量單位為股，和 FinMind 相同）。FinMind 失敗時的備援。"""
    end = taipei_now().date()
    start = end - timedelta(days=min(int(calendar_days), 360))
    data = _fugle_get(f"historical/candles/{stock_code}", {
        "from": start.isoformat(), "to": end.isoformat(), "timeframe": "D",
        "fields": "open,high,low,close,volume", "sort": "asc",
    })
    rows = data.get("data") or []
    if not rows:
        raise ToolDataError(f"{stock_code} 富果日K沒有資料")
    df = pd.DataFrame(rows).rename(columns={"date": "Date", "open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"})
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    for column in ("Open", "High", "Low", "Close", "Volume"):
        df[column] = pd.to_numeric(df.get(column), errors="coerce")
    return (df.dropna(subset=["Date", "Open", "High", "Low", "Close"])
            .drop_duplicates(subset=["Date"], keep="last").sort_values("Date").set_index("Date")
            [["Open", "High", "Low", "Close", "Volume"]])


LIVE_FUGLE_FALLBACK = os.getenv("DISCORD_AI_LIVE_FUGLE_FALLBACK", "0").strip().lower() in ("1", "true", "yes", "on")


def _yahoo_stock_quote(code: str, market: str = "") -> Dict[str, Any]:
    """奇摩的今天報價換成 _append_intraday_bar 要的格式。奇摩沒有「正式收盤」旗標，一律算暫定。"""
    import yahoo_quotes
    raw = yahoo_quotes.stock_quote(code, market)
    if not raw:
        return {}
    close = float(raw["price"])
    open_ = float(raw.get("open") or 0) or close
    now = taipei_now()
    return {"date": pd.Timestamp(str(raw["exchange_date"])).normalize(), "time": str(raw.get("trade_time") or "")[:5],
            "open": open_, "high": max(float(raw.get("high") or 0), open_, close),
            "low": min(float(raw.get("low") or 0) or close, open_, close), "close": close,
            "volume_shares": float(raw.get("lots") or 0) * 1000,
            "is_live": (now.hour, now.minute) < MARKET_CLOSE_HHMM, "is_close_confirmed": False, "source": "奇摩"}


def _live_stock_quote(code: str, market: str = "") -> Dict[str, Any]:
    """今天這一根：先奇摩；奇摩沒有才用富果。測試版富果預設不備援（DISCORD_AI_LIVE_FUGLE_FALLBACK=1 才開），
    正式版 /ace 原本就用富果，奇摩抓不到時仍退回富果，不讓管理員少了今天這一根。"""
    quote = _yahoo_stock_quote(code, market)
    if quote or not (LIVE_FUGLE_FALLBACK or not closed_quotes_only()):
        return quote
    with quote_policy(admin_live=True, stock_live=True):
        return fetch_fugle_quote(code)


def _append_intraday_bar(code: str, stock_df: pd.DataFrame, market: str = "") -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """日K還沒有今天這一根時，按需接上「今天」的 OHLCV；其他 K 棒照舊用快取。

    只抓使用者正在問的股票，不做全市場預抓。FinMind 或官方收盤表有今天的日K後，這裡就不再接，
    自動改用正式收盤資料。富果 isClose=True 才寫入持久化日K；奇摩沒有收盤旗標，一律不寫。
    """
    now = taipei_now()
    if not stock_live_quotes() or now.weekday() >= 5 or (now.hour, now.minute) < (9, 0):
        return stock_df, {}
    if current_api_priority() == "background":
        # 背景掃描（型態分數、底庫維護）一律只用已收盤 K 棒，
        # 否則全市場逐檔抓即時報價會把每分鐘額度吃光，使用者問的那一檔反而拿不到。
        return stock_df, {}
    last_date = pd.Timestamp(stock_df.index.max()).normalize()
    if last_date >= pd.Timestamp(now.date()):
        return stock_df, {}
    try:
        quote = _live_stock_quote(code, market)
    except Exception as exc:  # 即時報價失敗不影響既有日K
        print(f"⚠️ {code} 即時報價略過：{type(exc).__name__}: {exc}", flush=True)
        return stock_df, {}
    if not quote or quote["date"] <= last_date:
        return stock_df, {}
    if quote["date"] != pd.Timestamp(now.date()):
        # 來源日期不是今天（例如開盤前來源仍回昨天的報價）：不可當成今天的盤中行情
        print(f"⚠️ {code} 即時報價日期 {_fmt_date(quote['date'])} 不是今天，不接盤中K棒", flush=True)
        return stock_df, {}
    source = str(quote.get("source") or "富果")
    volume_shares = quote["volume_shares"] if "volume_shares" in quote else _quote_volume_shares(quote["trade_volume"])
    bar = pd.DataFrame(
        [[quote["open"], quote["high"], quote["low"], quote["close"], volume_shares]],
        index=pd.DatetimeIndex([quote["date"]]), columns=["Open", "High", "Low", "Close", "Volume"],
    )
    merged = pd.concat([stock_df[["Open", "High", "Low", "Close", "Volume"]], bar])
    confirmed = bool(quote.get("is_close_confirmed"))
    info = {"date": _fmt_date(quote["date"]), "time": quote["time"], "is_live": quote["is_live"],
            "is_close_confirmed": confirmed,
            "post_close_provisional": bool(not confirmed and (now.hour, now.minute) >= MARKET_CLOSE_HHMM),
            "cumulative_volume_lots": _num(volume_shares / 1000, 0),
            "volume_suspect": _volume_suspect(volume_shares, stock_df)}
    if confirmed:
        local_market_cache.save_confirmed_bar(code, quote["date"], quote["open"], quote["high"], quote["low"],
                                              quote["close"], volume_shares, market=market, source="Fugle-close")
        with _PROVISIONAL_CLOSE_LOCK:
            _PROVISIONAL_CLOSES.pop(code, None)
    elif info["post_close_provisional"] and source == "富果":   # 背景重查收盤走富果，奇摩的不排，等 FinMind 有今天的日K
        with _PROVISIONAL_CLOSE_LOCK:
            _PROVISIONAL_CLOSES[code] = {"last_checked": time.time(), "market": market, "date": quote.get("date", "")}
    if info["volume_suspect"]:
        print(f"⚠️ {code} 盤中累計量和近 20 日均量差距異常（{volume_shares:,.0f} 股），已標記為可疑", flush=True)
    state = "正式收盤" if confirmed else ("盤後暫定" if info["post_close_provisional"] else "盤中暫定")
    print(f"⏱️ {code} 接上{source}即時報價：{info['date']} {info['time']}｜{quote['close']}｜{state}", flush=True)
    return merged, info


def provisional_close_stats() -> Dict[str, Any]:
    with _PROVISIONAL_CLOSE_LOCK:
        return {"count": len(_PROVISIONAL_CLOSES), "codes": list(_PROVISIONAL_CLOSES)[:20]}

def recheck_provisional_closes(max_items: int = 5) -> Dict[str, int]:
    """背景只重查「今天已被使用者問過、13:30 後仍未確認收盤」的股票。

    每檔至少隔 POST_CLOSE_RECHECK_MINUTES 才再查一次，且走 background API budget；
    不掃全市場，因此不會用這個功能把 Fugle 60/min 吃滿。
    """
    if closed_quotes_only():
        return {"checked": 0, "confirmed": 0, "pending": 0}
    now = taipei_now()
    if now.weekday() >= 5 or (now.hour * 60 + now.minute) < 13 * 60 + 30:
        return {"checked": 0, "confirmed": 0, "pending": provisional_close_stats()["count"]}
    due_before = time.time() - POST_CLOSE_RECHECK_MINUTES * 60
    with _PROVISIONAL_CLOSE_LOCK:
        due = [(code, dict(info)) for code, info in _PROVISIONAL_CLOSES.items() if float(info.get("last_checked", 0)) <= due_before]
    checked = confirmed_count = 0
    for code, info in due[:max(1, int(max_items))]:
        if not fugle_background_allowed():
            break
        try:
            with api_priority("background"):
                quote = fetch_fugle_quote(code)
            checked += 1
            if quote.get("is_close_confirmed"):
                volume_shares = _quote_volume_shares(float(quote.get("trade_volume") or 0))
                local_market_cache.save_confirmed_bar(
                    code, quote["date"], quote["open"], quote["high"], quote["low"], quote["close"],
                    volume_shares, market=str(info.get("market") or ""), source="Fugle-close-recheck")
                with _PROVISIONAL_CLOSE_LOCK:
                    _PROVISIONAL_CLOSES.pop(code, None)
                confirmed_count += 1
                print(f"✅ {code} 延遲收盤重新確認完成｜{quote.get('date')} {quote.get('time')}", flush=True)
            else:
                with _PROVISIONAL_CLOSE_LOCK:
                    if code in _PROVISIONAL_CLOSES:
                        _PROVISIONAL_CLOSES[code]["last_checked"] = time.time()
                print(f"⏳ {code} 延遲收盤仍未確認｜{quote.get('date')} {quote.get('time')}", flush=True)
        except Exception as exc:
            with _PROVISIONAL_CLOSE_LOCK:
                if code in _PROVISIONAL_CLOSES:
                    _PROVISIONAL_CLOSES[code]["last_checked"] = time.time()
            print(f"⚠️ {code} 延遲收盤重新確認失敗｜{err_text(exc)}", flush=True)
    return {"checked": checked, "confirmed": confirmed_count, "pending": provisional_close_stats()["count"]}


def price_source_note(bundle: Dict[str, Any]) -> str:
    """給 AI 與圖片看的資料說明；盤中／盤後暫定都明確標示，個股無交易日也寫出來。"""
    note = _price_source_base(bundle)
    gaps = bundle.get("data_gaps") or []
    if gaps:
        shown = "、".join(gaps) if len(gaps) <= 3 else f"近期有 {len(gaps)} 個交易日"
        note += f"；{shown} 該股無交易資料（可能暫停交易、休市或無成交），均線以實際交易日計算"
    import price_adjustment
    basis = price_adjustment.basis_note(closed_frame(bundle))
    return note + ("；" + basis if basis else "")


def _price_source_base(bundle: Dict[str, Any]) -> str:
    info = bundle.get("intraday") or {}
    if not info:
        return "日K收盤資料（非盤中即時）"
    if info.get("post_close_provisional"):
        return f"日K＋今日盤後暫定報價（{info['date']} {info['time']}；將再次確認是否完成收盤）"
    if info.get("is_live"):
        return f"日K＋盤中即時報價（{info['date']} {info['time']}，今天的 K 棒、均線與型態分數仍會變動；最終以收盤為準）"
    return f"日K＋今日正式收盤報價（{info['date']}）"



# ============================================================
# 大盤／櫃買指數（FinMind TaiwanStockPrice 的 TAIEX／TPEx，與個股同一條資料線）
# ============================================================

INDEX_CODES = {"TAIEX": "加權指數", "TPEX": "櫃買指數"}
# 11-04（測試版 11-03 移植，/ask、/ace 都開放）：台指期型態頁。價格走 taifex_futures.price_bundle（近月連續日 K＋奇摩即時），
# 不在股票名冊；沒有公司行動、分點、個股法人，成交量單位是口
FUTURES_CODES = {"TXF": "台指期"}       # 名稱用 AI 會寫的「台指期」，事實核對才認得是在講這檔
INDEX_FINMIND_ID = {"TAIEX": "TAIEX", "TPEX": "TPEx"}
_INDEX_ALIASES = (
    ("TAIEX", ("大盤", "加權指數", "加權", "台股指數", "台股大盤", "集中市場", "TAIEX", "台積電權值")),
    ("TPEX", ("櫃買", "櫃買指數", "上櫃指數", "OTC指數", "櫃檯買賣", "TPEX", "OTC")),
)


def resolve_index_code(text: str) -> str:
    """問句裡有沒有指到大盤或櫃買；兩個都提到時以先出現的為準。"""
    value = str(text or "").upper()
    found = []
    for code, names in _INDEX_ALIASES:
        for name in names:
            position = value.find(str(name).upper())
            if position >= 0:
                found.append((position, code))
                break
    return min(found)[1] if found else ""


def _fetch_index_daily(code: str) -> pd.DataFrame:
    """指數日K：欄位與個股完全相同，後面所有指標、型態評分都能直接沿用。"""
    kf = core()
    end = taipei_now()
    start = end - timedelta(days=400)
    started = time.perf_counter()
    try:
        raw = kf._finmind_get_data(
            "TaiwanStockPrice", data_id=INDEX_FINMIND_ID.get(code, code),
            start_date=start.strftime("%Y-%m-%d"), end_date=end.strftime("%Y-%m-%d"), allow_empty=False,
        ).fillna(0)
        record_api_event("FinMindData", status=200, latency=time.perf_counter() - started)
    except Exception:
        record_api_event("FinMindData", status=500, latency=time.perf_counter() - started)
        raise
    frame = raw.rename(columns={"date": "Date", "open": "Open", "max": "High", "min": "Low",
                                "close": "Close", "Trading_Volume": "Volume"})
    missing = {"Date", "Open", "High", "Low", "Close"} - set(frame.columns)
    if missing:
        raise ToolDataError("指數資料欄位不足：" + str(sorted(missing)))
    if "Volume" not in frame.columns:
        frame["Volume"] = 0.0
    frame = frame[["Date", "Open", "High", "Low", "Close", "Volume"]].copy()
    frame["Date"] = pd.to_datetime(frame["Date"], errors="coerce")
    for column in ("Open", "High", "Low", "Close", "Volume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = (frame.dropna(subset=["Date", "Open", "High", "Low", "Close"])
             .drop_duplicates(subset=["Date"], keep="last").sort_values("Date").set_index("Date"))
    if frame.empty:
        raise ToolDataError(INDEX_CODES.get(code, code) + " 沒有可用的日K資料")
    return frame



# 大盤／櫃買盤中即時指數：證交所 MIS，一個請求、免金鑰，不佔富果每分鐘額度。
MIS_INDEX_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
MIS_INDEX_CHANNEL = {"TAIEX": "tse_t00.tw", "TPEX": "otc_o00.tw"}
MIS_INDEX_HEADERS = {"User-Agent": "Mozilla/5.0 AceAI/1.0", "Accept": "application/json",
                     "Referer": "https://mis.twse.com.tw/stock/index.jsp"}
# 指數盤中報價優先用富果（和個股同一套來源）；富果沒有或失敗時自動改用證交所 MIS。
FUGLE_INDEX_BASE_URL = FUGLE_BASE_URL.rsplit("/", 1)[0] + "/index"
FUGLE_INDEX_SYMBOL = {
    "TAIEX": os.getenv("DISCORD_AI_FUGLE_INDEX_TAIEX", "IX0001").strip() or "IX0001",
    "TPEX": os.getenv("DISCORD_AI_FUGLE_INDEX_TPEX", "IX0118").strip() or "IX0118",
}


def _fugle_index_get(path: str) -> Dict[str, Any]:
    """和 _fugle_get 相同的金鑰輪替與額度控管，只是走 index 端點。"""
    if closed_quotes_only() and path.strip("/").startswith("intraday/"):
        raise ToolDataError("即時指數已停用，請使用正式收盤資料")
    kf = core()
    attempts = max(1, len(FUGLE_API_KEYS) or 1)
    last_error: Optional[Exception] = None
    for _ in range(attempts):
        _reserve_fugle_slot()
        started = time.perf_counter(); status = 0
        try:
            response = kf.get_thread_session().get(
                f"{FUGLE_INDEX_BASE_URL}/{path}",
                headers={"X-API-KEY": _fugle_key(), "Accept": "application/json"},
                timeout=(4, FUGLE_TIMEOUT),
            )
            status = int(response.status_code)
            if status in (401, 403, 429):
                last_error = ToolDataError(f"富果 API 回應 {status}")
                if _fugle_rotate_key():
                    continue
                raise last_error
            response.raise_for_status()
            return response.json() or {}
        finally:
            record_api_event("Fugle", status=status, latency=time.perf_counter() - started)
    raise last_error or ToolDataError("富果指數 API 無可用金鑰")


def _first_number(data: Dict[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        value = _num(data.get(key))
        if value:
            return value
    return None


def fetch_fugle_index_quote(code: str) -> Dict[str, Any]:
    """富果盤中指數報價；欄位名稱在不同版本略有差異，所以多給幾個候選鍵。"""
    symbol = FUGLE_INDEX_SYMBOL.get(str(code).upper())
    if not symbol:
        raise ToolDataError(f"沒有對應的富果指數代碼：{code}")
    data = _fugle_index_get(f"intraday/quote/{symbol}")
    close = _first_number(data, "index", "lastPrice", "closePrice", "price", "previousClose")
    day = _parse_sheet_date(data.get("date"))
    if not close or day is None:
        raise ToolDataError("富果指數報價缺少指數或日期")
    open_ = _first_number(data, "openIndex", "open", "openPrice") or close
    high = _first_number(data, "highIndex", "high", "highPrice") or close
    low = _first_number(data, "lowIndex", "low", "lowPrice") or close
    stamp = str(data.get("lastUpdated") or "")
    try:
        moment = datetime.fromtimestamp(int(stamp) / (1_000_000 if len(stamp) > 13 else 1_000), TAIPEI_TZ)
        clock = moment.strftime("%H:%M")
    except (TypeError, ValueError, OSError):
        clock = taipei_now().strftime("%H:%M")
    return {"date": pd.Timestamp(day).normalize(), "time": clock, "open": open_, "high": high,
            "low": low, "close": close,
            "previous_close": _first_number(data, "previousClose") or 0.0, "source": "富果"}



def fetch_index_quote(code: str) -> Dict[str, Any]:
    """指數盤中報價：先用富果（和個股同一個來源），失敗才用證交所 MIS。只開即時、沒開富果的題目直接用 MIS。"""
    if closed_quotes_only():
        return fetch_mis_index_quote(code) if stock_live_quotes() else {}
    if FUGLE_API_KEYS or FUGLE_API_KEY:
        try:
            return fetch_fugle_index_quote(code)
        except Exception as exc:
            print(f"⚠️ {code} 富果指數報價失敗，改用證交所即時指數：{type(exc).__name__}: {exc}", flush=True)
    return fetch_mis_index_quote(code)


def mis_item_is_today(item: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """MIS 每筆報價的 d（YYYYMMDD）要是今天；帶了日期但不是今天＝前一交易日資料。
    10-27 審核（測試版 11-03 移植）：沒帶日期＝無法證明是今天的資料，不當成今天（原本直接放行）。"""
    day = str((item or {}).get("d") or "").strip()
    if not day:
        return False
    return day == (now or taipei_now()).strftime("%Y%m%d")


def fetch_mis_index_quote(code: str) -> Dict[str, Any]:
    """證交所 MIS 指數報價（免金鑰、不佔富果額度）。"""
    if not stock_live_quotes():
        return {}
    channel = MIS_INDEX_CHANNEL.get(str(code).upper())
    if not channel:
        raise ToolDataError(f"不支援的指數代碼：{code}")
    started = time.perf_counter()
    status = 0
    try:
        session = core().get_thread_session()
        response = session.get(MIS_INDEX_URL, params={"ex_ch": channel, "json": "1", "delay": "0"},
                               headers=MIS_INDEX_HEADERS, timeout=(4, 8))
        status = int(response.status_code)
        response.raise_for_status()
        payload = response.json() or {}
    finally:
        record_api_event("TWSE-MIS", status=status, latency=time.perf_counter() - started)
    rows = payload.get("msgArray") or []
    if not rows:
        raise ToolDataError("指數即時報價沒有資料")
    row = rows[0]
    try:
        close = float(row.get("z") or row.get("o") or 0)
        open_ = float(row.get("o") or close)
        high = float(row.get("h") or close)
        low = float(row.get("l") or close)
        previous = float(row.get("y") or 0)
        day = pd.Timestamp(str(row.get("d") or "")).normalize()
    except (TypeError, ValueError) as exc:
        raise ToolDataError("指數即時報價格式不符") from exc
    if close <= 0 or pd.isna(day):
        raise ToolDataError("指數即時報價無效")
    return {"date": day, "time": str(row.get("t") or "")[:5], "open": open_, "high": high,
            "low": low, "close": close, "previous_close": previous, "source": "證交所"}


def _append_index_intraday(code: str, frame: pd.DataFrame) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """日K還沒有今天這一根時，接上 MIS 的盤中指數。指數沒有成交量，量留 0。"""
    now = taipei_now()
    if not stock_live_quotes() or now.weekday() >= 5 or (now.hour, now.minute) < (9, 0):
        return frame, {}
    if current_api_priority() == "background":
        return frame, {}
    last_date = pd.Timestamp(frame.index.max()).normalize()
    if last_date >= pd.Timestamp(now.date()):
        return frame, {}
    try:
        quote = _cached(f"index_quote_{code}", max(20, TTL_INTRADAY_SECONDS), lambda: fetch_index_quote(code))
    except Exception as exc:
        print(f"⚠️ {code} 指數即時報價略過：{type(exc).__name__}: {exc}", flush=True)
        return frame, {}
    if not quote or quote["date"] <= last_date:
        return frame, {}
    if quote["date"] != pd.Timestamp(now.date()):
        print(f"⚠️ {code} 指數報價日期 {_fmt_date(quote['date'])} 不是今天，不接盤中K棒", flush=True)
        return frame, {}
    bar = pd.DataFrame([[quote["open"], quote["high"], quote["low"], quote["close"], 0.0]],
                       index=pd.DatetimeIndex([quote["date"]]),
                       columns=["Open", "High", "Low", "Close", "Volume"])
    merged = pd.concat([frame[["Open", "High", "Low", "Close", "Volume"]], bar])
    live = (now.hour * 60 + now.minute) <= MARKET_CLOSE_HHMM[0] * 60 + MARKET_CLOSE_HHMM[1]
    info = {"date": _fmt_date(quote["date"]), "time": quote["time"], "is_live": live,
            "is_close_confirmed": False, "post_close_provisional": not live,
            "cumulative_volume_lots": None, "volume_suspect": False,
            "volume_note": "指數沒有成交量資料，今天這根不判斷量能"}
    print(f"⏱️ {code} 接上指數即時報價（{quote.get('source', '-')}）：{info['date']} {info['time']}｜{quote['close']}｜"
          + ("盤中暫定" if live else "盤後暫定"), flush=True)
    return merged, info


def _load_index_bundle(code: str) -> Dict[str, Any]:
    kf = core()

    def build() -> Dict[str, Any]:
        frame = _formal_daily_frame(_cached("index_daily_" + code, TTL_PRICE_SECONDS, lambda: _fetch_index_daily(code)))
        closed = kf.calculate_indicators(frame)
        closed["Close_prev"] = closed["Close"].shift(1)
        merged, intraday = _append_index_intraday(code, frame)
        if not intraday:
            return {"df": closed, "closed_df": closed, "market": "index", "intraday": {},
                    "daily_source": "指數日K收盤資料"}
        df = kf.calculate_indicators(merged)
        df.attrs.update(merged.attrs)
        df["Close_prev"] = df["Close"].shift(1)
        # 指數盤中沒有量，均量沿用前一日，不讓今天這根把均量拉成 0。
        for column in ("MV5", "MV20"):
            if column in df.columns and len(df) > 1:
                df.iloc[-1, df.columns.get_loc(column)] = df[column].iloc[-2]
        return {"df": df, "closed_df": closed, "market": "index", "intraday": intraday,
                "daily_source": "指數日K收盤資料"}

    ttl = TTL_INTRADAY_SECONDS if INTRADAY_ENABLE and intraday_session_now() else TTL_PRICE_SECONDS
    prefix = _price_cache_prefix()
    return _cached(prefix + code, ttl, build)


def _price_cache_prefix() -> str:
    """背景只有收盤 K；只開即時、沒開富果的題目有今天那一根，要和同一個快取區的純收盤版本分開存。"""
    if current_api_priority() == "background":
        return "price_closed_"
    return "price_live_" if closed_quotes_only() and stock_live_quotes() else "price_"


FUTURES_ID = os.getenv("DISCORD_AI_FUTURES_ID", "TX").strip() or "TX"


def get_futures_positions(days: int = 10) -> Dict[str, Any]:
    """三大法人台指期未平倉（FinMind）。只陳述口數與變化，不作多空判斷。"""
    kf = core()
    end = taipei_now()
    start = end - timedelta(days=max(max(5, int(days or 10)) * 2 + 10, int(INST_CHART_DAYS * 1.5) + 10))
    started = time.perf_counter()
    try:
        raw = kf._finmind_get_data(
            "TaiwanFuturesInstitutionalInvestors", data_id=FUTURES_ID,
            start_date=start.strftime("%Y-%m-%d"), end_date=end.strftime("%Y-%m-%d"), allow_empty=False)
        record_api_event("FinMindData", status=200, latency=time.perf_counter() - started)
    except Exception as exc:
        record_api_event("FinMindData", status=500, latency=time.perf_counter() - started)
        raise ToolDataError("台指期未平倉資料暫時無法取得") from exc
    if raw is None or raw.empty:
        raise ToolDataError("台指期未平倉沒有資料")
    frame = raw.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = frame.dropna(subset=["date"]).sort_values("date")
    dates = sorted({d for d in frame["date"]})
    if not dates:
        raise ToolDataError("台指期未平倉沒有有效日期")
    latest, previous = dates[-1], (dates[-2] if len(dates) > 1 else None)

    def rows_for(day) -> Dict[str, Dict[str, float]]:
        out = {}
        subset = frame[frame["date"] == day]
        for _, row in subset.iterrows():
            name = str(row.get("institutional_investors") or "")
            long_oi = float(row.get("long_open_interest_balance_volume") or 0.0)
            short_oi = float(row.get("short_open_interest_balance_volume") or 0.0)
            out[name] = {"long": long_oi, "short": short_oi, "net": long_oi - short_oi}
        return out

    today_rows = rows_for(latest)
    prev_rows = rows_for(previous) if previous is not None else {}
    investors = []
    for name in ("外資", "外資及陸資", "投信", "自營商"):
        info = today_rows.get(name)
        if not info:
            continue
        before = (prev_rows.get(name) or {}).get("net")
        investors.append({
            "investor": name,
            "long_oi": int(info["long"]), "short_oi": int(info["short"]), "net_oi": int(info["net"]),
            "net_text": ("淨多 " if info["net"] >= 0 else "淨空 ") + format(int(abs(info["net"])), ","),
            "change_vs_prev": int(info["net"] - before) if before is not None else None,
        })
    def key_of(name: str) -> str:
        return "foreign" if "外資" in name else "invest" if "投信" in name else "dealer" if "自營" in name else ""

    rows = []
    for day in dates[-INST_CHART_DAYS:]:
        row: Dict[str, Any] = {"date": day.strftime("%Y/%m/%d")}
        for name, info in rows_for(day).items():
            if key_of(name) and key_of(name) not in row:
                row[key_of(name)] = info["net"]
        rows.append(row)
    return {
        "rows": rows,
        "futures_id": FUTURES_ID, "data_date": latest.strftime("%Y/%m/%d"),
        "previous_date": previous.strftime("%Y/%m/%d") if previous is not None else "",
        "investors": investors,
        "definition_note": "未平倉口數含現貨避險部位，不能單獨當作多空訊號；僅供參考",
        "foreign_summary": foreign_oi_summary(rows),
    }


def _oi_change_text(change: float, net: float) -> str:
    """淨部位變化用口語寫：目前淨空時，淨部位變小＝淨空增加；目前淨多時，變大＝淨多增加。"""
    if change == 0:
        return "持平"
    side = "淨空" if net < 0 else "淨多"
    grow = change < 0 if net < 0 else change > 0
    return f"{side}{'增加' if grow else '減少'} {abs(int(change)):,} 口"


def foreign_oi_summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """11-04（測試版 11-03 移植）：台指期解讀要多說明外資空單——程式先算好給 AI（給 AI 的逐日只剩 5 天，趨勢不能讓 AI 自己算）：
    目前淨部位、較前一日、近 5 個交易日、同方向連續幾天、近 N 日（副圖同一段）淨空最多／最少在哪。"""
    nets = [(r["date"], float(r["foreign"])) for r in rows if r.get("foreign") is not None]
    if len(nets) < 2:
        return {}
    last = nets[-1][1]
    diffs = [b - a for (_, a), (_, b) in zip(nets, nets[1:])]
    streak = 0
    for d in reversed(diffs):
        if d != 0 and (d > 0) == (diffs[-1] > 0):
            streak += 1
        else:
            break
    base5 = nets[-6][1] if len(nets) >= 6 else nets[0][1]
    low, high = min(nets, key=lambda x: x[1]), max(nets, key=lambda x: x[1])
    side = "淨空" if last < 0 else "淨多"
    out = {"外資淨部位": f"{side} {abs(int(last)):,} 口", "資料日": nets[-1][0],
           "較前一日": _oi_change_text(diffs[-1], last),
           "近5個交易日": _oi_change_text(last - base5, last),
           f"近{len(nets)}日淨空最多": f"{abs(int(low[1])):,} 口（{low[0][5:]}）" if low[1] < 0 else "這段期間沒有淨空",
           f"近{len(nets)}日淨部位最偏多": f"{'淨多' if high[1] >= 0 else '淨空'} {abs(int(high[1])):,} 口（{high[0][5:]}）"}
    if streak >= 2 and diffs[-1] != 0:
        out["連續"] = f"{_oi_change_text(diffs[-1], last).split(' ')[0]}連續 {streak} 天"
    return out


RETAIL_FUTURES = (("MTX", "小台"), ("TMF", "微台"))


def _contract_expiry(contract: str) -> str:
    """期貨契約到期日（週三結算）：月契約＝該月第 3 個週三，週契約 YYYYMMWn＝第 n 個週三。無法判斷回空字串。"""
    import calendar
    m = re.fullmatch(r"(\d{4})(\d{2})(?:W(\d))?", str(contract or ""))
    if not m:
        return ""
    year, month, nth = int(m.group(1)), int(m.group(2)), int(m.group(3) or 3)
    weds = [d for d in range(1, calendar.monthrange(year, month)[1] + 1) if calendar.weekday(year, month, d) == 2]
    return f"{year:04d}-{month:02d}-{weds[nth - 1]:02d}" if nth <= len(weds) else ""


def get_retail_futures(days: int = 0) -> Dict[str, Any]:
    """小台（MTX）、微台（TMF）散戶多空比（FinMind，和永豐期貨同一套算法，09/24 實測數字完全一致）：
    散戶多單＝全市場未平倉－三大法人多單；散戶空單＝全市場未平倉－三大法人空單；
    散戶多空比＝(散戶多單－散戶空單)÷全市場未平倉×100%。全市場未平倉＝一般盤各契約加總（價差單、當天結算到期的契約不計）。"""
    days = int(days or INST_CHART_DAYS)

    def build() -> Dict[str, Any]:
        kf = core()
        end = taipei_now()
        start = (end - timedelta(days=int(days * 1.5) + 10)).strftime("%Y-%m-%d")
        out: Dict[str, Dict[str, Dict[str, float]]] = {}
        for futures_id, _ in RETAIL_FUTURES:
            started = time.perf_counter()
            try:
                daily = kf._finmind_get_data("TaiwanFuturesDaily", data_id=futures_id, start_date=start,
                                             end_date=end.strftime("%Y-%m-%d"), allow_empty=False)
                inst = kf._finmind_get_data("TaiwanFuturesInstitutionalInvestors", data_id=futures_id, start_date=start,
                                            end_date=end.strftime("%Y-%m-%d"), allow_empty=False)
                record_api_event("FinMindData", status=200, latency=time.perf_counter() - started)
            except Exception as exc:
                record_api_event("FinMindData", status=500, latency=time.perf_counter() - started)
                raise ToolDataError("散戶多空比資料暫時無法取得") from exc
            oi: Dict[str, float] = defaultdict(float)
            for row in daily.to_dict("records"):
                contract, day = str(row.get("contract_date") or ""), str(row.get("date"))[:10]
                if (str(row.get("trading_session")) == "position" and "/" not in contract
                        and _contract_expiry(contract) != day):          # 當天結算到期的契約不算
                    oi[day] += float(row.get("open_interest") or 0)
            longs: Dict[str, float] = defaultdict(float)
            shorts: Dict[str, float] = defaultdict(float)
            for row in inst.to_dict("records"):
                day = str(row.get("date"))[:10]
                longs[day] += float(row.get("long_open_interest_balance_volume") or 0)
                shorts[day] += float(row.get("short_open_interest_balance_volume") or 0)
            for day, total in oi.items():
                if total > 0 and day in longs:
                    rl, rs = total - longs[day], total - shorts[day]
                    out.setdefault(day, {})[futures_id] = {"long": rl, "short": rs, "oi": total,
                                                           "ratio": round((rl - rs) / total * 100, 2)}
        dates = [d for d in sorted(out) if all(f in out[d] for f, _ in RETAIL_FUTURES)][-days:]
        if not dates:
            raise ToolDataError("散戶多空比沒有有效日期")
        latest = out[dates[-1]]
        return {
            "data_date": dates[-1].replace("-", "/"),
            "contracts": [{"futures_id": f, "name": n, "retail_long": int(latest[f]["long"]),
                           "retail_short": int(latest[f]["short"]), "open_interest": int(latest[f]["oi"]),
                           "ratio_pct": latest[f]["ratio"],
                           "ratio_prev_pct": out[dates[-2]][f]["ratio"] if len(dates) > 1 else None}
                          for f, n in RETAIL_FUTURES],
            "rows": [{"date": d.replace("-", "/"), **{f: out[d][f]["ratio"] for f, _ in RETAIL_FUTURES}} for d in dates],
            "definition_note": "散戶＝全市場未平倉扣掉三大法人；散戶多空比＝(散戶多單－散戶空單)÷全市場未平倉；僅供參考，不作多空判斷",
        }
    return _cached(f"retail_futures:{days}:{taipei_now():%Y-%m-%d-%H}", 1800, build)


# 已確認來源沒有更新資料的股票（停牌等）：code -> (日期, 本地最後一根 K 棒日期)，當天不再重抓。
_STALE_CHECKED: Dict[str, Tuple[str, str]] = {}
DAILY_READY_MINUTE = _env_int("DISCORD_AI_DAILY_READY_MINUTE", 15 * 60 + 30)   # 收盤日K通常此時已入底庫


def expected_last_close(now: Any = None) -> pd.Timestamp:
    """Independent official calendar plus both-market completion; unavailable coverage stays explicit."""
    return local_market_cache.market_close_status(now or taipei_now(), DAILY_READY_MINUTE)["expected_date"]


def _missing_trading_days(df: pd.DataFrame) -> List[str]:
    """用官方交易日表檢查日K 中間有沒有缺交易日（只看內部缺口，停牌股尾端沒資料不算）。

    均線、布林、KD 都是「往前數 N 根」算的，缺一天不會報錯只會算錯，所以這一關要擋在出圖前面。
    日曆取不到時回傳空清單，不因為檢查失敗而擋住回答。
    """
    if getattr(_LOCAL_ONLY, "on", False):
        if df is None or len(df) < 2: return []
        sessions = local_market_cache.market_sessions_between(df.index[0], df.index[-1])
        if sessions is None: return []
        have = {pd.Timestamp(x).strftime("%Y-%m-%d") for x in df.index}
        return [d for d in sessions if d not in have]
    try:
        if df is None or len(df) < 2:
            return []
        index = pd.DatetimeIndex(df.index).normalize()
        first, last = index[max(0, len(index) - 70)], index[-1]
        have = set(index)
        sessions = [pd.Timestamp(x).normalize() for x in core()._get_official_trading_dates(first, last)]
        if sessions:
            local_market_cache.save_market_sessions(first, last, sessions, "既有官方交易日查詢")
        return [d.strftime("%Y-%m-%d") for d in sessions if d not in have]
    except Exception as exc:   # 休市表失敗時照常回答，只是少了這道檢查
        print(f"⚠️ 交易日連續性檢查略過：{type(exc).__name__}: {exc}", flush=True)
        return []


# code → (日期, 已確認無資料的交易日)：同一天不再為同一個缺口重抓 FinMind。
_ACCEPTED_GAPS: Dict[str, Tuple[str, Tuple[str, ...]]] = {}


def legal_gap_days(code: str, gaps: List[str]) -> List[str]:
    """能證明合法的缺口：全市場確認休市（上市＋上櫃都明確回覆無交易），或該股所屬市場當天收盤快照 complete
    卻沒有這檔（交易所快照＋其他來源都沒有＝確定沒成交）。其餘一律不算（包含 DB 讀不到）。"""
    if not gaps:
        return []
    try:
        import market_data   # 延遲載入（market_data 也 import 本模組）
        market_data.verify_days(list(gaps))   # 從沒查過的日子當場向交易所查證（例如颱風假），結果存 DB
    except Exception as exc:
        print(f"⚠️ {code} 缺口查證略過｜{type(exc).__name__}: {exc}", flush=True)
    try:
        closed = set(local_market_cache.market_closed_days(gaps))
        absent = set(local_market_cache.stock_absent_confirmed(code, [d for d in gaps if d not in closed]))
    except local_market_cache.DBError:
        return []
    return [d for d in gaps if d in closed or d in absent]


def _save_daily_cache(code, frame, market="", source="", confirmed=True):
    """Persist verified source bars when possible; storage failure is not a source-data failure."""
    import sqlite3
    try:
        local_market_cache.save_bars(code, frame, market=market, source=source, confirmed=confirmed)
        if confirmed:
            import spot_history
            spot_history.save_prices(code, frame, market, source)
    except (sqlite3.Error, OSError) as exc:
        print(f"⚠️ {code} 日K快取寫入失敗｜來源={source}｜資料庫={local_market_cache.DB_PATH}｜"
              f"{type(exc).__name__}: {exc}｜保留本次來源資料供後續核實；未保存到磁碟", flush=True)


def _repair_daily(code: str, df: pd.DataFrame, gaps: List[str], source: str,
                  allow_finmind: bool = True) -> Tuple[pd.DataFrame, str]:
    """日K 有缺口時，用另一個來源補：本地底庫與 FinMind 都試一次，原本的資料優先。
    背景工作（allow_finmind=False）只用本地底庫，不佔會員查詢要用的 FinMind 額度。"""
    columns = ["Open", "High", "Low", "Close", "Volume"]
    frames, labels = [df[columns]], [source]
    try:
        persistent = local_market_cache.load_bars(code, limit=max(70, local_market_cache.KEEP_DAYS))
        if persistent and persistent.get("count"):
            frames.append(persistent["df"][columns])
            labels.append("本地底庫")
    except Exception as exc:
        print(f"⚠️ {code} 缺口補資料：本地底庫失敗｜{type(exc).__name__}: {exc}", flush=True)
    try:
        if not allow_finmind:
            raise ToolDataError("背景工作不用 FinMind 補缺口")
        stock_df, market, _ = core().fetch_stock_data_yf(code, period=PRICE_FETCH_PERIOD)
        stock_df = _drop_invalid_bars(code, stock_df, "FinMind")
        stock_df = _formal_daily_frame(stock_df)
        if stock_df is not None and not stock_df.empty:
            _save_daily_cache(code, stock_df, market=str(market or ""), source="FinMind", confirmed=True)
            frames.append(stock_df[columns])
            labels.append("FinMind")
    except Exception as exc:
        print(f"⚠️ {code} 缺口補資料：FinMind 略過｜{type(exc).__name__}: {exc}", flush=True)
    merged = pd.concat(frames)
    merged = merged[~pd.DatetimeIndex(merged.index).normalize().duplicated(keep="first")].sort_index()
    remain = _missing_trading_days(merged)
    print(f"🩹 {code} 日K 缺 {'、'.join(gaps)}（來源 {source}）｜嘗試 {'＋'.join(labels[1:]) or '無其他來源'}｜"
          + ("已補齊" if not remain else f"仍缺 {'、'.join(remain)}"), flush=True)
    return merged, ("＋".join(labels[:2]) if len(labels) > 1 else source)


def _drop_invalid_bars(code: str, frame: pd.DataFrame, source: str) -> pd.DataFrame:
    """拿掉價格為 0／NaN、OHLC 矛盾的 K 棒（冷門股沒成交的日子 FinMind 會回 0 價），和本地底庫同一套 valid_bar 規則。
    拿掉的日子變成缺口，交給 legal_gap_days 用「所屬市場收盤完整、卻沒有這檔」證明確定沒成交。"""
    if frame is None or frame.empty:
        return frame
    if str(code) in get_emerging_codes():
        # 10-16：興櫃的 FinMind「開盤」是參考價／均價，常落在當日高低之外（例 3585 10/15 開 68.75、高 66.7），
        # 不是壞資料：開盤夾回高低區間，其餘照常檢查（價格為 0 的無成交日仍會拿掉）
        frame = frame.copy()
        frame["Open"] = frame["Open"].clip(lower=frame["Low"], upper=frame["High"])
    ok = [local_market_cache.valid_bar(r.Open, r.High, r.Low, r.Close, 0.0 if pd.isna(r.Volume) else r.Volume)
          for r in frame[["Open", "High", "Low", "Close", "Volume"]].itertuples(index=False)]
    bad = len(ok) - sum(ok)
    if bad:
        print(f"⚠️ {code} 日K 拿掉 {bad} 根不合理的 K 棒（來源 {source}，多為無成交日回 0 價），不拿來算均線", flush=True)
    return frame[ok] if bad else frame


def _formal_daily_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """盤中不接受來源混入的當日日K；正式日K尚未發布時維持最近收盤日。"""
    if not closed_quotes_only() or frame is None or frame.empty:
        return frame
    now = taipei_now()
    today = now.date()
    allow_today = (now.hour, now.minute) >= (13, 35)
    dates = pd.to_datetime(frame.index).date
    mask = [d <= today if allow_today else d < today for d in dates]
    closed = frame.loc[mask].copy()
    if closed.empty:
        raise ToolDataError("最近正式收盤資料尚未取得，不使用盤中資料補足")
    return closed


def _load_price_bundle(stock_code: str, spot_history_mode: bool = False) -> Dict[str, Any]:
    """日K：FinMind 為主、失敗改富果日K；盤中再接上富果即時報價。指標沿用 calculate_indicators。"""
    kf = core()
    if str(stock_code or "").strip().upper() in INDEX_CODES:
        return _load_index_bundle(str(stock_code).strip().upper())
    if str(stock_code or "").strip().upper() in FUTURES_CODES:
        import taifex_futures
        return taifex_futures.price_bundle()
    code = kf._normalize_stock_name_code_key(stock_code)

    import request_runtime
    request = request_runtime.state()
    request_key = (code, locals().get("spot_history_mode", False), getattr(_LOCAL_ONLY, "on", False), intraday_session_now())
    if request is not None:
        with request_runtime._LOCK:
            cached_request = request.setdefault("price_bundles", {}).get(request_key)
        if cached_request is not None:
            return cached_request

    def daily() -> Tuple[pd.DataFrame, str, str]:
        # 先讀 Persistent Volume / 本機 SQLite 的最近 70 日。只要資料仍夠新，就不再打 FinMind。
        persistent = local_market_cache.load_bars(code, limit=max(70, local_market_cache.KEEP_DAYS))
        if getattr(_LOCAL_ONLY, "on", False):
            # 10-11：local_only（族群總覽、背景重算）一律不連網；本地底庫不足就跳過這檔
            if persistent and persistent.get("count", 0) >= 30:
                return persistent["df"], str(persistent.get("market") or ""), "本地市場底庫（離線）"
            raise ToolDataError(f"{code} 本地日K不足，離線模式略過")
        today = taipei_now().strftime("%Y-%m-%d")
        local_last = ""
        if persistent and persistent.get("count", 0) >= 69:
            local_last = pd.Timestamp(persistent["last_date"]).strftime("%Y-%m-%d")
            gap = (pd.Timestamp(taipei_now().date()) - persistent["last_date"]).days
            # 停牌股永遠 gap>5，每次都重抓 FinMind 也拿不到新的；今天確認過一次就不再問。
            stale_key = f"{today} {taipei_now().hour}"     # 停牌／資料源還沒更新：同一小時只問一次
            if persistent["last_date"] >= expected_last_close() or _STALE_CHECKED.get(code) == (stale_key, local_last):
                return persistent["df"], str(persistent.get("market") or ""), "本地69日歷史快取"
        if current_api_priority() == "background" and not finmind_background_allowed():
            # 10-07：背景（型態分數底庫等）抓日K原本不受額度保護，冷門股湊不滿 69 根就每輪打 FinMind，部署後一次吃光 3 支 Token。
            # 額度不足時背景只用本地市場底庫；底庫也沒有就跳過，等會員查詢時再抓。
            if persistent and persistent.get("count", 0) >= 30:
                return persistent["df"], str(persistent.get("market") or ""), "本地市場底庫（背景）"
            raise ToolDataError(f"{code} 背景保留 FinMind 額度給會員，暫不抓日K")
        try:
            started = time.perf_counter()
            stock_df, market, _ = kf.fetch_stock_data_yf(code, period=PRICE_FETCH_PERIOD)
            record_api_event("FinMindData", status=200, latency=time.perf_counter()-started)
            stock_df = _drop_invalid_bars(code, stock_df, "FinMind")
            stock_df = _formal_daily_frame(stock_df)
            if stock_df is not None and not stock_df.empty:
                _save_daily_cache(code, stock_df, market=str(market or ""), source="FinMind", confirmed=True)
                if local_last and pd.Timestamp(stock_df.index[-1]).strftime("%Y-%m-%d") <= local_last:
                    _STALE_CHECKED[code] = (f"{today} {taipei_now().hour}", local_last)
                return stock_df, str(market or ""), "FinMind 日K"
            error: Exception = ToolDataError(f"{code} FinMind 沒有股價資料")
        except Exception as exc:  # FinMind 失敗時才以富果歷史日K備援；正常盤中不拿富果做歷史預抓。
            record_api_event("FinMindData", status=500)
            error = exc
        if not (FUGLE_API_KEYS or FUGLE_API_KEY):
            print(f"⚠️ {code} 股價取得失敗（無富果備援）：{type(error).__name__}: {error}", flush=True)
            raise ToolSourceError(f"{code} 暫時取不到股價資料")   # 細節只寫 Log，不外漏給會員
        print(f"⚠️ {code} FinMind 股價失敗，才改用富果歷史日K備援：{type(error).__name__}: {error}", flush=True)
        days = int(re.search(r"\d+", PRICE_FETCH_PERIOD).group(0)) if re.search(r"\d+", PRICE_FETCH_PERIOD) else 180
        frame = _drop_invalid_bars(code, fetch_fugle_daily(code, days), "富果日K")
        frame = _formal_daily_frame(frame)
        _save_daily_cache(code, frame, market="", source="Fugle-history-fallback", confirmed=True)
        return frame, "", "富果日K備援"

    def build() -> Dict[str, Any]:
        daily_df, market, daily_source = daily() if getattr(_LOCAL_ONLY, "on", False) else _cached(f"price_daily_{code}_{source_stamp(code)}", TTL_PRICE_SECONDS, daily)
        if spot_history_mode:
            # 10-20（測試版移植）：分點回測要一年價格；問過的股票另存一年日K（spot_history），和近期日K合併
            import spot_history
            archived = spot_history.load_prices(code)
            if archived is not None and not archived.empty:
                daily_df = pd.concat([archived, daily_df]).sort_index()
                daily_df = daily_df[~daily_df.index.duplicated(keep='last')]
                cutoff = pd.Timestamp(taipei_now().date()) - pd.Timedelta(days=365)
                daily_df = daily_df.loc[daily_df.index >= cutoff]
        daily_df = _formal_daily_frame(daily_df)
        merged, intraday = _append_intraday_bar(code, daily_df, market)
        gaps = _missing_trading_days(merged)
        today = taipei_now().strftime("%Y-%m-%d")
        accepted = _ACCEPTED_GAPS.get(code)
        known = set(accepted[1]) if accepted and accepted[0] == today else set()
        if set(gaps) - known:
            # 已證實合法的缺口（颱風假等全市場休市、確定沒成交）不必補；只有沒證據的缺口才用本地底庫＋FinMind 補。
            # 以前每檔股票的 7/10 颱風假都會各打一次 FinMind，背景型態分數一跑就把每小時額度吃光。
            # 10-16：興櫃常常整天沒成交，又不在上市櫃收盤快照裡（無法用快照證明）→ 缺口一律視為無成交
            emerging_gaps = set(gaps) if str(code) in get_emerging_codes() else set()
            legal = set(legal_gap_days(code, gaps)) | emerging_gaps
            unproven = [d for d in gaps if d not in legal]
            if unproven:
                daily_df, daily_source = _repair_daily(code, daily_df, unproven, daily_source,
                                                       allow_finmind=current_api_priority() != "background")
                daily_df = _formal_daily_frame(daily_df)
                CACHE.set(f"price_daily_{code}", (daily_df, market, daily_source), TTL_PRICE_SECONDS)
                merged, intraday = _append_intraday_bar(code, daily_df, market)
            gaps = _missing_trading_days(merged)
            unproven = [d for d in gaps if d not in set(legal_gap_days(code, gaps)) and str(code) not in get_emerging_codes()]
            if unproven:
                # 補不回來、又沒有休市或停牌證據的缺口：均線／布林會算錯，寧可不答（不假設是停牌或休市）。
                # 有證據的缺口不限天數：冷門股常常好幾天沒成交、重大訊息暫停交易也可能連續好幾天沒有價格。
                raise ToolDataError(f"{code} 日K 缺少 {'、'.join(unproven or gaps)} 的資料，資料不完整，暫時無法做技術分析")
            if gaps:
                # 有證據的缺口（全市場確認休市，或所屬市場收盤快照完整卻沒有這檔＝確定沒成交）才照常分析並標註。
                _ACCEPTED_GAPS[code] = (today, tuple(gaps))
                shown = "、".join(gaps) if len(gaps) <= 3 else f"{gaps[0]} 等 {len(gaps)} 天"
                if __import__("log_switch").enabled("datawarn"):   # 10-20：平常不印，需要時開「休市紀錄」（同測試版）
                    print(f"⚠️ {code} 日K {shown} 已確認為休市、該股無成交或暫停交易，照常分析", flush=True)
        # 底庫與日K快取保持原始價，只在分析入口還原一次。
        import price_adjustment
        raw_closed = daily_df.copy()
        raw_merged = merged.copy()
        actions = get_corporate_actions(code)
        jumps = str(code) in get_emerging_codes()   # 10-16：興櫃價格跳動不當成未核實斷層
        try:
            daily_df = price_adjustment.adjust_shares(daily_df, actions, as_of=merged.index[-1], allow_jumps=jumps)
            merged = price_adjustment.adjust_shares(merged, actions, allow_jumps=jumps)
        except ValueError:
            # FinMind 回應成功但事件漏列，也必須查官方參考價；成功空表不等於沒有事件。
            actions = _recover_corporate_reference(code, actions)
            try:
                daily_df = price_adjustment.adjust_shares(raw_closed, actions, as_of=raw_merged.index[-1], allow_jumps=jumps)
                merged = price_adjustment.adjust_shares(raw_merged, actions, allow_jumps=jumps)
            except ValueError as exc:
                raise ToolDataError(str(exc)) from exc
        closed = kf.calculate_indicators(daily_df)
        closed.attrs.update(daily_df.attrs)
        closed["Close_prev"] = closed["Close"].shift(1)
        if not intraday:
            return {"df": closed, "closed_df": closed, "market": market, "intraday": {}, "daily_source": daily_source,
                    "data_gaps": list(gaps), "raw_closed_df": raw_closed, "corporate_actions": actions}
        df = kf.calculate_indicators(merged)
        df.attrs.update(merged.attrs)
        df["Close_prev"] = df["Close"].shift(1)
        # 均量只用已收盤的日子：盤中累計量不算進 MV5／MV20（早盤會把均量拉低、量比失真）。
        for column in ("MV5", "MV20"):
            if column in df.columns and len(df) > 1:
                df.iloc[-1, df.columns.get_loc(column)] = df[column].iloc[-2]
        return {"df": df, "closed_df": closed, "market": market, "intraday": intraday, "daily_source": daily_source,
                "data_gaps": list(gaps), "raw_closed_df": raw_closed, "corporate_actions": actions}

    ttl = TTL_INTRADAY_SECONDS if INTRADAY_ENABLE and intraday_session_now() else TTL_PRICE_SECONDS
    # 背景掃描的結果不含盤中 K 棒，另存一個 key，免得使用者接著問同一檔時
    # 拿到背景剛寫進去、沒有即時價的版本。
    prefix = _price_cache_prefix()
    from request_runtime import check_budget
    check_budget()
    if getattr(_LOCAL_ONLY, "on", False):
        bundles = _LOCAL_ONLY.bundles
        key = (code, locals().get("spot_history_mode", False))
        if key not in bundles:
            bundles[key] = build()
        result = bundles[key]
    else:
        result = _cached(f"{prefix}{code}_{source_stamp(code)}" + ("_spot_year_v4" if locals().get("spot_history_mode", False) else ""), ttl, build)
    sessions = local_market_cache.market_sessions_between(result["closed_df"].index[0], result["closed_df"].index[-1])
    if sessions is not None:
        result["closed_df"].attrs["trading_sessions"] = sessions
    result["freshness"] = local_market_cache.market_close_status(taipei_now(), DAILY_READY_MINUTE)
    raw = result.get("raw_closed_df")
    if raw is not None:
        result["input_fp"] = frame_fingerprint(raw)
        result["source_fp"] = analysis_fingerprint(result["input_fp"], result.get("corporate_actions") or {})
    if request is not None:
        with request_runtime._LOCK:
            result = request.setdefault("price_bundles", {}).setdefault(request_key, result)
    return result


def closed_frame(bundle: Dict[str, Any]) -> pd.DataFrame:
    """評分、訊號、大量區用：只含已收盤 K 棒（盤中暫定 K 棒另外當作「盤中觀察」）。"""
    return bundle.get("closed_df") if bundle.get("closed_df") is not None else bundle["df"]


def intraday_observation(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """盤中狀態和前一日收盤確認狀態的差異：只描述「盤中暫時」，一律標註尚待收盤確認。"""
    info = bundle.get("intraday") or {}
    if not info:
        return {}
    df, closed = bundle["df"], closed_frame(bundle)
    now, last = df.iloc[-1], closed.iloc[-1]
    price, closed_close = _num(now.get("Close")), _num(last.get("Close"))
    changes: List[str] = []
    positions: Dict[str, str] = {}
    for n in (5, 10, 20, 60):
        key = f"MA{n}"
        live_ma, closed_ma = _num(now.get(key)), _num(last.get(key))
        if price is None or live_ma is None:
            continue
        live_pos = _ma_position(price, live_ma)["position"]
        positions[key] = live_pos
        closed_pos = _ma_position(closed_close, closed_ma)["position"] if closed_close is not None and closed_ma is not None else "資料不足"
        if live_pos != closed_pos and live_pos in ("站上", "跌破"):
            changes.append(f"盤中暫時{live_pos} {key}（前一日收盤為{closed_pos}），尚待收盤確認")
    upper, lower = _num(now.get("BB_UPPER")), _num(now.get("BB_LOWER"))
    if price is not None and upper is not None and price > upper:
        changes.append("盤中暫時站上布林上軌，尚待收盤確認")
    elif price is not None and lower is not None and price < lower:
        changes.append("盤中暫時跌破布林下軌，尚待收盤確認")
    return {
        "status": "盤中暫時" if info.get("is_live") else "今日收盤（日K尚未更新）",
        "time": info.get("time", ""),
        "price": price,
        "change_pct": _pct(price, closed_close),
        "ma_positions": positions,
        "changes": changes,
        "cumulative_volume_lots": info.get("cumulative_volume_lots"),
        "volume_suspect": bool(info.get("volume_suspect")),
        "volume_note": "盤中累計量用時段分布推估全日量（估算值，收盤前會變動）" if info.get("is_live") else "",
    }


def _stock_identity(stock_code: str) -> Tuple[str, str]:
    raw = str(stock_code or "").strip().upper()
    if raw in INDEX_CODES:
        return raw, INDEX_CODES[raw]
    if raw in FUTURES_CODES:
        return raw, FUTURES_CODES[raw]
    code = core()._normalize_stock_name_code_key(stock_code)
    if not code:
        raise ToolDataError("股票代號不可為空")
    try:
        name = resolve_stock_name(code)
    except ToolDataError:
        name = ""
    return code, name


PRICE_SOURCE_NOTE = "日K收盤資料（非盤中即時）"


# ============================================================
# Tool 1：股價概況
# ============================================================

def _volume_trend(df: pd.DataFrame) -> Dict[str, Any]:
    """量能趨勢（只用已收盤日）：近 5 日均量相對前 20 日、連續放大天數、20 日內最大量。

    讓 AI 不必自己從 K 線猜「量有沒有放大」；這些都是 Python 算好的事實。
    """
    try:
        volume = pd.to_numeric(df["Volume"], errors="coerce").dropna()
    except (KeyError, TypeError):
        return {}
    if len(volume) < 25:
        return {}
    recent5 = float(volume.iloc[-5:].mean())
    prior20 = float(volume.iloc[-25:-5].mean())
    today = float(volume.iloc[-1])
    rising = 0
    for i in range(len(volume) - 1, 0, -1):
        if volume.iloc[i] > volume.iloc[i - 1]:
            rising += 1
        else:
            break
    ratio = recent5 / prior20 if prior20 else None
    if ratio is None:
        level = "資料不足"
    elif ratio >= 2.0:
        level = "明顯放大"
    elif ratio >= 1.3:
        level = "溫和放大"
    elif ratio <= 0.7:
        level = "明顯萎縮"
    else:
        level = "持平"
    return {
        "today_lots": _num(today / 1000, 0),
        "avg5_lots": _num(recent5 / 1000, 0),
        "prior20_avg_lots": _num(prior20 / 1000, 0),
        "recent5_vs_prior20": _num(ratio, 2),
        "level": level,
        "rising_streak_days": rising,
        "is_20d_high_volume": bool(today >= float(volume.iloc[-20:].max())),
    }


def _intraday_volume_estimate(code: str, bundle: Dict[str, Any], live: bool, suspect: bool) -> Dict[str, Any]:
    """盤中用時段量能分布估今日全日量，並和昨日、5 日均量、20 日均量比較。"""
    if not live or suspect or code in FUTURES_CODES:   # 台指期有日盤＋夜盤，個股的時段分布不適用
        return {}
    try:
        import intraday_volume
        closed = closed_frame(bundle)
        if closed is None or closed.empty:
            return {}
        last = closed.iloc[-1]
        lots = lambda v: float(v) / 1000 if v is not None and float(v) > 0 else None
        cumulative = _num((bundle.get("intraday") or {}).get("cumulative_volume_lots"))
        return intraday_volume.estimate(
            code, str(bundle.get("market") or "twse"), cumulative,
            prev_day_lots=lots(_num(last.get("Volume"))),
            mv5_lots=lots(_num(last.get("MV5"))), mv20_lots=lots(_num(last.get("MV20"))))
    except Exception as exc:
        print(f"⚠️ {code} 盤中量能估算略過：{err_text(exc)}", flush=True)
        return {}


def get_stock_overview(stock_code: str) -> Dict[str, Any]:
    """最新一根日K的收盤、漲跌幅、成交量（張）、5／20日均量與量比。"""
    code, name = _stock_identity(stock_code)
    bundle = _load_price_bundle(code)
    df = bundle["df"]
    latest = df.iloc[-1]
    close = _num(latest.get("Close"))
    prev_close = _num(latest.get("Close_prev"))
    change = _num(close - prev_close) if close is not None and prev_close is not None else None
    volume = _num(latest.get("Volume"), 4)
    mv5 = _num(latest.get("MV5"), 4)
    mv20 = _num(latest.get("MV20"), 4)
    live = bool((bundle.get("intraday") or {}).get("is_live"))
    suspect = bool((bundle.get("intraday") or {}).get("volume_suspect"))
    unit = 1 if code in FUTURES_CODES else 1000     # 股數→張；台指期本來就是口
    if live or suspect:
        # 盤中累計量不和全日均量比較；可疑量能也不計算量比。
        ratio5 = ratio20 = None
    else:
        ratio5 = _num(volume / mv5) if volume is not None and mv5 else None
        ratio20 = _num(volume / mv20) if volume is not None and mv20 else None
    return {
        "stock_code": code,
        "stock_name": name,
        "market": bundle["market"],
        "data_date": _fmt_date(df.index[-1]),
        "data_source": price_source_note(bundle),
        "input_fp": bundle.get("input_fp", ""),
        "source_fp": bundle.get("source_fp", ""),
        "freshness": bundle.get("freshness", {}),
        "intraday": bundle.get("intraday") or {},
        "open": _num(latest.get("Open")),
        "high": _num(latest.get("High")),
        "low": _num(latest.get("Low")),
        "close": close,
        "prev_close": prev_close,
        "change": change,
        "change_pct": _pct(close, prev_close),
        "volume_lots": _num(volume / unit, 0) if volume is not None else None,
        "mv5_lots": _num(mv5 / unit, 0) if mv5 is not None else None,
        "mv20_lots": _num(mv20 / unit, 0) if mv20 is not None else None,
        "volume_ratio_vs_mv5": ratio5,
        "volume_ratio_vs_mv20": ratio20,
        "volume_trend": _volume_trend(closed_frame(bundle)) if not suspect else {},
        "intraday_volume_estimate": _intraday_volume_estimate(code, bundle, live, suspect),
        "volume_status": "盤中累計量（尚未收盤）" if live else ("量能資料可疑，不判讀" if suspect else "收盤成交量"),
        "volume_unit_note": ("成交量與均量單位為口（台指期近月，日K＝前一晚夜盤＋當天日盤）；量比＝當日量 ÷ 均量" if code in FUTURES_CODES
                             else "成交量與均量單位為張；量比＝當日量 ÷ 均量；盤中改用時段分布估算全日量"),
    }


# ============================================================
# Tool 2：技術指標
# ============================================================

def _ma_position(close: Optional[float], ma: Optional[float]) -> Dict[str, Any]:
    if close is None or ma is None:
        return {"value": ma, "position": "資料不足", "distance_pct": None}
    if close > ma:
        position = "站上"
    elif close < ma:
        position = "跌破"
    else:
        position = "持平"
    return {"value": ma, "position": position, "distance_pct": _pct(close, ma)}


def _recent_ma_cross(df: pd.DataFrame, column: str, lookback: int = 3) -> Dict[str, Any]:
    """最近 lookback 根 K 棒內是否真正穿越均線（前一日在另一側才算）。"""
    result = {"just_broke_above": False, "just_broke_below": False, "cross_date": ""}
    if column not in df.columns or len(df) < 2:
        return result
    for idx in range(len(df) - 1, max(0, len(df) - lookback) - 1, -1):
        if idx < 1:
            break
        prev, curr = df.iloc[idx - 1], df.iloc[idx]
        if any(pd.isna(v) for v in (prev["Close"], prev[column], curr["Close"], curr[column])):
            continue
        if prev["Close"] <= prev[column] and curr["Close"] > curr[column]:
            result.update(just_broke_above=True, cross_date=_fmt_date(df.index[idx]))
            break
        if prev["Close"] >= prev[column] and curr["Close"] < curr[column]:
            result.update(just_broke_below=True, cross_date=_fmt_date(df.index[idx]))
            break
    return result


def _ma_alignment(values: Dict[int, Optional[float]]) -> str:
    ma5, ma10, ma20, ma60 = (values.get(n) for n in (5, 10, 20, 60))
    if None in (ma5, ma10, ma20, ma60):
        return "資料不足"
    if ma5 > ma10 > ma20 > ma60:
        return "多頭排列"
    if ma5 < ma10 < ma20 < ma60:
        return "空頭排列"
    return "均線糾結（未形成多空排列）"


def _bollinger_position(close: Optional[float], upper: Optional[float], mid: Optional[float], lower: Optional[float]) -> str:
    if None in (close, upper, mid, lower):
        return "資料不足"
    if close > upper:
        return "突破上軌"
    if close >= mid:
        return "位於中軌與上軌之間"
    if close >= lower:
        return "位於下軌與中軌之間"
    return "跌破下軌"


MA_DEDUCTION_DAYS = _env_int("DISCORD_AI_MA_DEDUCTION_DAYS", 5)


def tick_size(price: float, code: str = "") -> float:
    """台股升降單位（證交所／櫃買）。代號 0 開頭（ETF、ETN、REITs）只分兩級：未滿 50 元 0.01、50 元以上 0.05。"""
    p = abs(float(price))
    if is_fund_code(code):
        return 0.01 if p < 50 else 0.05
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1.0 if p < 1000 else 5.0


def tick_above(x: float, code: str = "") -> float:
    """嚴格高於 x 的第一個合法價位（「收至少 X」的 X）。"""
    t = tick_size(x, code)
    v = (math.floor(x / t + 1e-9) + 1) * t
    return round(v, 2)


def limit_prices(ref: float, code: str = "") -> Tuple[float, float]:
    """（跌停價, 漲停價）：參考價 ±10%，依升降單位往內捨入（一般情況；除權息參考價另計）。"""
    down, up = ref * 0.9, ref * 1.1
    td, tu = tick_size(down, code), tick_size(up, code)
    return round(math.ceil(down / td - 1e-9) * td, 2), round(math.floor(up / tu + 1e-9) * tu, 2)


def tomorrow_condition(now: str, rise_at: float, code: str = "") -> str:
    """圖卡只寫明天的確切條件（後天以後依前一天實際收盤而變，不寫成確定門檻）。"""
    p = tick_above(rise_at, code)
    text = f"{p:,.2f}".rstrip("0").rstrip(".")
    return f"明天收至少 {text} " + ("才續揚" if now == "上揚" else "才轉揚")


FLAT_RATIO = 0.0002   # 均線一天變動小於 MA 的 0.02%＝走平（direction 與失敗值共用）


def ma_flip_prices(deduction: float, n: int, ma: float) -> Tuple[float, float]:
    """明天收盤的方向門檻（與 direction 同一套分類，走平容許範圍以明天的新均線計）。

    明天變化 c＝(收盤−扣抵價)/n、新均線＝ma+c；上揚要 c > FLAT×(ma+c)，下彎要 c < −FLAT×(ma+c)。
    回傳（收盤「高於」它才上揚, 收盤「低於」它才下彎）；落在兩者之間（含剛好等於扣抵價）＝走平。
    """
    m = abs(ma)
    return deduction + n * FLAT_RATIO * m / (1 - FLAT_RATIO), deduction - n * FLAT_RATIO * m / (1 + FLAT_RATIO)


def analyze_ma_deduction(df: pd.DataFrame, periods: Sequence[int] = (5, 10, 20, 60), days: int = MA_DEDUCTION_DAYS,
                         code: str = "") -> Dict[str, Any]:
    """均線扣抵：明天的 MA_n 會移除 n 個交易日前那根收盤（扣抵價）。

    明日均線變化 ＝（明日收盤 − 扣抵價）÷ n，所以收盤高於扣抵價均線才會上揚。
    推算假設「收盤維持今天價位」，逐日扣掉未來 days 根扣抵價，找出均線是否會轉向；只是條件推算，不是預測。
    """
    closes = pd.to_numeric(df["Close"], errors="coerce").dropna()
    if closes.empty:
        return {}
    close = float(closes.iloc[-1])
    result: Dict[str, Any] = {}
    for n in periods:
        if len(closes) < n + 1:
            continue
        start = len(closes) - n
        ma = float(closes.iloc[start:].mean())
        flat = abs(ma) * FLAT_RATIO
        k = max(1, min(days, n))
        deductions = [float(v) for v in closes.iloc[start:start + k]]
        dates = [_fmt_date(d) for d in closes.index[start:start + k]]
        changes = [(close - d) / n for d in deductions]
        rise_at, fall_at = ma_flip_prices(deductions[0], n, ma)

        def direction(change: float) -> str:
            return "上揚" if change > flat else "下彎" if change < -flat else "走平"

        now = direction((close - float(closes.iloc[start - 1])) / n)
        turn, turn_day = "", None                # 舊評分用（略過走平、用今天容差）；新評分改看 path
        for day, change in enumerate(changes, 1):
            future = direction(change)
            if future != "走平" and future != now:
                turn, turn_day = ("轉下彎" if future == "下彎" else "轉上揚"), day
                break
        # 10-08 逐日模擬（收盤不變）：每天先算當天新均線，再用新均線的 FLAT_RATIO 判向；門檻用前一日均線解
        sim, path, rises = ma, [], []
        for dprice in deductions:
            rises.append(ma_flip_prices(dprice, n, sim)[0])
            new = sim + (close - dprice) / n
            ch, tol = new - sim, FLAT_RATIO * abs(new)
            path.append("上揚" if ch > tol else "下彎" if ch < -tol else "走平")
            sim = new
        first_change = next((i for i, x in enumerate(path, 1) if x != now), None)
        turn_text = tomorrow_condition(now, rise_at, code) if (first_change or now != "上揚") else ""
        projected = ma + sum(changes)
        high, low = max(deductions), min(deductions)
        above_close = ma > close
        if turn == "轉下彎":
            signal = (f"MA{n} 目前{now}，但未來 {k} 日扣抵價最高 {high:,.2f} 高於現價；收盤若維持 {close:,.2f}，"
                      f"{turn_phrase(turn, turn_day)}" + ("，且均線在股價上方，下彎後容易形成壓力" if above_close else ""))
        elif turn == "轉上揚":
            signal = (f"MA{n} 目前{now}，未來 {k} 日扣抵價最低 {low:,.2f} 低於現價；收盤若維持 {close:,.2f}，"
                      f"{turn_phrase(turn, turn_day)}")
        elif now == "上揚" and "走平" in path:
            signal = f"MA{n} 上揚，但收盤不變時第 {path.index('走平') + 1} 日起可能走平；{turn_text}"
        elif now == "上揚":
            signal = f"MA{n} 上揚，未來 {k} 日扣抵價（{low:,.2f}～{high:,.2f}）不高於現價，收盤維持不變時仍續揚"
        elif now == "下彎":
            signal = (f"MA{n} 下彎，未來 {k} 日扣抵價（{low:,.2f}～{high:,.2f}）不低於現價，收盤維持不變時仍續彎"
                      + ("，均線在股價上方，壓力未解除" if above_close else ""))
        else:
            signal = f"MA{n} 走平，未來 {k} 日扣抵價 {low:,.2f}～{high:,.2f}"
        result[f"MA{n}"] = {
            "value": _num(ma),
            "direction_now": now,
            "next_deduction_price": _num(deductions[0]),
            "next_deduction_date": dates[0],
            "tomorrow_close_needed_to_rise": _num(deductions[0]),
            "deduction_days": k,
            "deduction_prices": [_num(v) for v in deductions],
            "deduction_high": _num(high),
            "deduction_low": _num(low),
            "projected_value_if_close_unchanged": _num(projected),
            "turn": turn,
            "turn_day": turn_day,
            "turn_text": turn_text,
            "path": path,                                   # 未來 days 日方向（收盤不變模擬；後面幾天依賴假設）
            "first_change_day": first_change,
            "change_dir": path[first_change - 1] if first_change else "",
            "first_down_day": next((i for i, x in enumerate(path, 1) if x == "下彎"), None),
            "rise_price_tomorrow": _num(tick_above(rise_at, code)),
            # 失敗值＝明天要扣掉的價格：上揚均線收盤低於它才轉彎；比跌停價還低＝跌停也續揚（強支撐）
            # 失敗值＝方向翻轉的門檻：上揚均線收盤要「高於」它才續揚；下彎均線收盤要「低於」它才續彎
            "fail_price": _num(rise_at if now == "上揚" else fall_at if now == "下彎" else deductions[0]),
            "limit_proof": ("跌停也續揚" if now == "上揚" and limit_prices(close, code)[0] > rise_at
                            else "漲停也續彎" if now == "下彎" and limit_prices(close, code)[1] < fall_at else ""),
            "ma_above_close": above_close,
            "signal": signal,
        }
        # 扣高／扣低：扣抵價低於現價＝扣低（均線易揚、助漲），高於現價＝扣高（均線易彎、壓力）
        low_flags = [d < close for d in deductions]
        if all(low_flags):
            trend = "扣低"
        elif not any(low_flags):
            trend = "扣高"
        else:
            highs = [str(i) for i, f in enumerate(low_flags, 1) if not f]
            lows = [str(i) for i, f in enumerate(low_flags, 1) if f]
            trend = (f"第{'、'.join(highs)}日扣高、其餘扣低" if len(highs) <= len(lows)
                     else f"第{'、'.join(lows)}日扣低、其餘扣高")
        move = projected - ma
        role = ("壓力" if above_close else "支撐") + ("上移" if move > flat * k else "下移" if move < -flat * k else "持平")
        result[f"MA{n}"].update({
            "deduct_trend": trend,
            "role_text": f"{role}至 {projected:,.2f}",
            "hold_prices_3d": [_num(tick_above(r, code)) for r in rises[:3]],   # 10-08：真正續揚門檻（逐日模擬；後兩日依賴收盤不變假設）
            "outlook": f"未來 {k} 日{trend}，{role}至 {projected:,.2f}（收盤不變推算）",
        })
    return result


_CORP_CACHE: Dict[str, Tuple[str, Dict[str, Any]]] = {}
_CORP_MARKET: Dict[str, Tuple[str, List[Dict[str, Any]]]] = {}
_CORP_LOCK = threading.Lock()                # 只用來取得下面的鎖，不在裡面查資料
_CORP_KEY_LOCKS: Dict[str, Any] = {}


def _corp_lock(key: str):
    """每檔股票（或每份全市場資料）各一把鎖：同一份同時只查一次；一檔查得慢，不會讓其他檔一起等。"""
    with _CORP_LOCK:
        return _CORP_KEY_LOCKS.setdefault(str(key), threading.RLock())


def _market_corp_rows(kf, dataset: str, start: str, today: str) -> List[Dict[str, Any]]:
    """全市場公司行動資料（一天一次，所有股票共用）。"""
    with _corp_lock(dataset):
        cached = _CORP_MARKET.get(dataset)
        if cached and cached[0] == today:
            return cached[1]
        raw = kf._finmind_get_data(dataset, start_date=start, end_date=today, allow_empty=True)
        rows = raw.to_dict("records") if raw is not None else []
        _CORP_MARKET[dataset] = (today, rows)
        return rows


def get_corporate_actions(code: str) -> Dict[str, Any]:
    with _corp_lock(code):
        return _get_corporate_actions_locked(str(code))


def _get_corporate_actions_locked(code: str) -> Dict[str, Any]:
    """公司行動事件（一天查一次）：核對除權息、分割、反分割及面額變更參考價；減資未涵蓋。
    查詢失敗回 status=failed（型態模組會標「公司行動資料未核實」，不當成沒有事件）。"""
    today = taipei_now().strftime("%Y-%m-%d")
    cached = _CORP_CACHE.get(code)
    if cached and cached[0] == today:
        result = cached[1]
        if result.get('complete') or time.monotonic() < result.get('_retry_at', 0):
            return result
    if getattr(_LOCAL_ONLY, "on", False):
        cached = _CORP_CACHE.get(str(code))
        saved = local_market_cache.get_state(f"corporate_snapshot_v2_{code}", {}) or {}
        if cached and cached[0] == taipei_now().strftime("%Y-%m-%d"):
            return dict(cached[1])
        if saved:
            return dict(saved)
        verified = local_market_cache.get_state(f"corporate_verified_v1_{code}", []) or []
        return {"status": "unverified", "items": verified, "complete": False,
                "coverage": ["離線：僅使用已保存公司行動；完整事件涵蓋範圍尚未核實"]}
    kf = core()
    start = (taipei_now() - timedelta(days=400)).strftime("%Y-%m-%d")
    import price_adjustment
    items: List[Dict[str, Any]] = []
    coverage = ["減資資料未涵蓋（資料源權限不足）"]
    successes = 0
    skip_finmind = current_api_priority() == "background" and not finmind_background_allowed()   # 背景只用一半額度
    try:
        if skip_finmind:
            raise RuntimeError("背景保留 FinMind 額度給會員")
        div = kf._finmind_get_data("TaiwanStockDividendResult", data_id=code, start_date=start, end_date=today, allow_empty=True)
        for r in (div.to_dict("records") if div is not None else []):
            kind = str(r.get("stock_or_cache_dividend") or "")
            items.append(price_adjustment.event_from_row(r, kind))
        successes += 1
    except Exception as exc:
        coverage.append(f"除權息資料暫時無法取得（{type(exc).__name__}）")
        if not skip_finmind:
            print(f"⚠️ 公司行動資料查詢失敗｜{code}｜{err_text(exc)}", flush=True)
    # 獨立查詢：除權息失敗不會阻斷分割／面額變更的核實資料。
    for dataset, kind in (("TaiwanStockSplitPrice", "分割"), ("TaiwanStockParValueChange", "面額變更")):
        if skip_finmind:
            continue
        try:
            rows = _market_corp_rows(kf, dataset, start, today)
            items += [price_adjustment.event_from_row(r, str(r.get('type') or kind))
                      for r in rows if str(r.get("stock_id")) == code]
            successes += 1
        except Exception as exc:
            coverage.append(f"{kind}資料暫時無法取得（{type(exc).__name__}）")
    # FinMind 額度或個別資料集失敗時，使用官方核實參考價；不以市場跌幅猜因子。
    saved = local_market_cache.get_state(f'corporate_verified_v1_{code}', []) or []
    current = {(e.get('date'), e.get('kind')): e for e in items}
    if successes < 3:
        import corporate_action_sources
        official = corporate_action_sources.twse_events(code, start, today)
        for event in official:
            key = (event['date'], event['kind'])
            if not current.get(key, {}).get('factor'):
                current[key] = event
        if official:
            print(f"ℹ️ 公司行動核實參考價備援｜{code}｜TWSE TWT49U｜{len(official)} 筆", flush=True)
    for event in saved:
        key = (event.get('date'), event.get('kind'))
        if start <= str(event.get('date', '')) <= today and not current.get(key, {}).get('factor'):
            current[key] = event
    items = sorted(current.values(), key=lambda e: e['date'])
    verified = [e for e in items if e.get('factor') and math.isfinite(float(e['factor'])) and float(e['factor']) > 0]
    if verified:
        local_market_cache.set_state(f'corporate_verified_v1_{code}', verified)
    result = {"status": "ok" if successes or verified else "failed", "items": items,
              "coverage": coverage, "complete": successes == 3,
              "_retry_at": time.monotonic() + 60}
    record_api_event("FinMindData", status=200 if successes else 500)
    local_market_cache.set_state(f"corporate_snapshot_v2_{code}", result)
    _CORP_CACHE[code] = (today, result)
    return result


def _recover_corporate_reference(code, actions):
    """斷層警示後再查官方資料，使用原始日K重算；來源仍不足就繼續拒絕分析。"""
    if getattr(_LOCAL_ONLY, "on", False):
        raise ToolDataError("公司行動參考價尚未核實；離線重算延後")
    import corporate_action_sources
    today = taipei_now().strftime('%Y-%m-%d')
    start = (taipei_now() - timedelta(days=400)).strftime('%Y-%m-%d')
    official = corporate_action_sources.twse_events(code, start, today)
    if not official:
        return actions
    with _corp_lock(code):
        result = dict(actions or {})
        items = {(e['date'], e['kind']): e for e in result.get('items') or []}
        for event in official:
            key = (event['date'], event['kind'])
            if not items.get(key, {}).get('factor'):
                items[key] = event
        result.update(status='ok', items=sorted(items.values(), key=lambda e: e['date']))
        local_market_cache.set_state(f"corporate_snapshot_v2_{code}", result)
        _CORP_CACHE[code] = (today, result)
        verified = [e for e in result['items'] if e.get('factor') and math.isfinite(float(e['factor'])) and float(e['factor']) > 0]
        local_market_cache.set_state(f'corporate_verified_v1_{code}', verified)
        print(f'ℹ️ 價格斷層重新核實｜{code}｜TWSE TWT49U｜{len(official)} 筆', flush=True)
        return result


def _kline_patterns(df: pd.DataFrame, code: str = "", provisional_today: bool = False) -> Dict[str, Any]:
    try:
        import kline_patterns
        events = get_corporate_actions(code) if code and code not in FUTURES_CODES else None   # 台指期沒有除權息
        result = kline_patterns.detect(df, events, provisional_today, state_key=f"tri_state_{code}" if code else "")   # 10-08：三入口共用跨日三角存檔（沒有存檔＝同一套冷重播）
        # 與管理員驗證圖同一個 detect 結果；舊通道/楔形/箱型不再替三角提供證據。
        clean_frame = df.dropna(subset=["Open", "High", "Low", "Close"]).sort_index()
        date = _fmt_date(clean_frame.index[-1]) if not clean_frame.empty else ""
        return kline_patterns.ai_pattern_facts(result, data_date=date, day=len(clean_frame) - 1)
    except Exception as exc:                       # 型態判斷失敗不影響其他技術資料
        print(f"⚠️ K 線型態判斷略過｜{err_text(exc)}", flush=True)
        return {"triangle_validation": {"status": "unavailable"}, "triangle": None}


FIB_REFERENCE = os.getenv("DISCORD_AI_FIB_REFERENCE", "1") != "0"


def _fib_reference(code: str) -> Dict[str, Any]:
    """11-04 移植（先給 /ace 管理員）：費波參考價給問型態的 AI 說明目標價、壓力支撐；失敗不影響其他技術資料。
    只在 ace_preview() 時算（要另抓約一年日K），/ask 不受影響。"""
    if not FIB_REFERENCE or not ace_preview() or code in INDEX_CODES or getattr(_LOCAL_ONLY, "on", False):
        return {}
    try:
        import fib_debug
        return fib_debug.ai_reference(code)
    except Exception as exc:
        print(f"⚠️ 費波參考價略過｜{code}｜{err_text(exc)}", flush=True)
        return {}


def _drawdown_facts(df: pd.DataFrame) -> Dict[str, Any]:
    """10-20：這波跌了多少——近 10 個交易日（約 2 週）高點（價、日）、距高點跌幅、今日漲跌、連跌天數、近 60 日前低（價、日）。
    使用者：重點是「短短 1～2 週就跌一大段」，所以看 10 日高點，不看 20 日。資料不足回空。"""
    try:
        tail20, tail60 = df.tail(10), df.tail(60)
        close = float(df["Close"].iloc[-1])
        high_at = tail20["High"].idxmax()
        low_at = tail60["Low"].idxmin()
        closes = [float(v) for v in df["Close"].tail(21)]
        down = 0
        for a, b in zip(reversed(closes[:-1]), reversed(closes[1:])):
            if b < a:
                down += 1
            else:
                break
        return {"high_10d": _num(tail20["High"].max()), "high_10d_date": _fmt_date(high_at),
                "from_high_pct": _num((close / float(tail20["High"].max()) - 1) * 100, 2),
                "today_change_pct": _num((closes[-1] / closes[-2] - 1) * 100, 2) if len(closes) >= 2 else None,
                "down_days": down,
                "low_60d": _num(tail60["Low"].min()), "low_60d_date": _fmt_date(low_at)}
    except Exception:
        return {}


def get_technical_analysis(stock_code: str) -> Dict[str, Any]:
    """重用既有指標；若已取得今日即時 K，型態相關數值採當下暫定 K 重新計算。

    盤中分數的用途是「現在此刻的技術結構」，不是正式收盤訊號；回傳欄位會明確標示盤中/盤後暫定。
    """
    kf = core()
    code, name = _stock_identity(stock_code)
    bundle = _load_price_bundle(code)
    intraday = bundle.get("intraday") or {}
    use_live = bool(LIVE_PATTERN_SCORE and intraday)
    df = bundle["df"] if use_live else closed_frame(bundle)
    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else latest
    close = _num(latest.get("Close"))
    ma_values = {n: _num(latest.get(f"MA{n}")) for n in (5, 10, 20, 60)}
    osc, prev_osc = _num(latest.get("OSC"), 4), _num(prev.get("OSC"), 4)
    if osc is None or prev_osc is None:
        osc_trend = "資料不足"
    elif abs(osc) > abs(prev_osc):
        osc_trend = "柱狀體擴大"
    elif abs(osc) < abs(prev_osc):
        osc_trend = "柱狀體縮小"
    else:
        osc_trend = "柱狀體持平"
    k9, d9 = _num(latest.get("K9")), _num(latest.get("D9"))

    def safe_signal(function: Callable[[pd.DataFrame], str]) -> str:
        try:
            return str(function(df) or "")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            print(f"⚠️ Discord AI 技術訊號計算略過：{function.__name__}｜{exc}")
            return ""

    return {
        "stock_code": code,
        "stock_name": name,
        "data_date": _fmt_date(df.index[-1]),
        "data_source": price_source_note(bundle),
        "input_fp": bundle.get("input_fp", ""),
        "source_fp": bundle.get("source_fp", ""),
        "freshness": bundle.get("freshness", {}),
        "intraday": intraday,
        "signal_status": (f"盤後暫定（{_fmt_date(df.index[-1])}；將再次確認收盤）" if intraday.get("post_close_provisional")
                          else f"盤中暫定（{_fmt_date(df.index[-1])} {intraday.get('time','')}；最終以收盤為準）" if use_live and intraday.get("is_live")
                          else f"收盤確認（{_fmt_date(df.index[-1])} 收盤）"),
        "intraday_observation": intraday_observation(bundle),
        "close": close,
        "moving_averages": {f"MA{n}": _ma_position(close, v) for n, v in ma_values.items()},
        "ma_alignment": _ma_alignment(ma_values),
        "ma20_cross_recent_3_days": _recent_ma_cross(df, "MA20"),
        "ma_deduction": analyze_ma_deduction(df, code=code),
        "kd": {
            "K9": k9,
            "D9": d9,
            "J9": _num(latest.get("J9")),
            "k_above_d": (k9 > d9) if k9 is not None and d9 is not None else None,
            "signals": safe_signal(kf.get_kd_signals),
        },
        "macd": {
            "DIF": _num(latest.get("DIF"), 3),
            "MACD": _num(latest.get("MACD"), 3),
            "OSC": _num(osc, 3),
            "osc_trend": osc_trend,
            "signals": safe_signal(kf.get_macd_signals),
        },
        "bollinger": analyze_bollinger(df),
        "ma_kline_signals": safe_signal(kf.get_ma_kline_signals),
        "kline_patterns": _kline_patterns(df, code, bool(use_live and (intraday.get("is_live") or intraday.get("post_close_provisional")))),
        "fib_reference": _fib_reference(code),   # 只用正式收盤 K；Bot 只在問型態時交給 AI（payload.fib_reference）
        # 給 AI 看近期走勢：近 10 日 K 棒（日期 開 高 低 收）＋均線近 3 日（看均線往上／往下彎）
        "drawdown": _drawdown_facts(df),
        "recent_bars_10": [[_fmt_date(i)[5:], _num(r.get("Open")), _num(r.get("High")), _num(r.get("Low")), _num(r.get("Close"))]
                           for i, r in df.iloc[-10:].iterrows()],
        "ma_recent_3d": {f"MA{n}": [_num(v) for v in df[f"MA{n}"].iloc[-3:]] for n in (5, 10, 20, 60) if f"MA{n}" in df},
        "indicator_definition": "MA＝收盤簡單均線；KD＝9日RSV；MACD＝12/26/9；布林＝20日±2倍標準差（與週報相同）",
    }


# ============================================================
# Tool 3：大量區（與週報圖卡同一套演算法）
# ============================================================

def _event_flags(recent_event: str) -> Dict[str, bool]:
    """把既有型態文字轉成布林旗標；文字本身由 _build_price_volume_pattern_payload 產生。"""
    text = str(recent_event or "")
    return {
        "recent_breakout": "突破最大量區" in text,
        "recent_breakdown": "跌破最大量區" in text,
        "retest_after_breakout": "回踩" in text,
        "rebound_test_after_breakdown": "反彈測試" in text,
    }


def get_volume_profile(stock_code: str) -> Dict[str, Any]:
    """重用 build_weekly_context、_calculate_weighted_volume_profile_stats、_build_price_volume_pattern_payload。

    週報圖卡的價量累積圖使用 ctx["plot_df"]（近 CHART_LOOKBACK 根日K）與 n_bins=40，
    這裡傳入完全相同的資料與參數，因此最大量區／第二大量區價格與圖卡一致。
    """
    kf = core()
    code, name = _stock_identity(stock_code)
    bundle = _load_price_bundle(code)
    # 大量區的「成交量分布」仍只用已收盤日，避免早盤累計量扭曲成本區；
    # 但股價相對量區的位置改用今日盤中/盤後暫定價格，讓型態分數能即時變動。
    df = closed_frame(bundle)
    ctx = kf.build_weekly_context(df, pd.DataFrame(), kf.WEEK_TRADING_DAYS)
    plot_df = ctx["plot_df"]
    stats = kf._calculate_weighted_volume_profile_stats(plot_df, n_bins=40)
    if not stats:
        raise ToolDataError(f"{code} 近期K線資料不足，無法計算大量區")
    pattern = kf._build_price_volume_pattern_payload(ctx, n_bins=40)

    bins, centers, profile = stats["bins"], stats["centers"], stats["profile"]
    max_idx, second_idx = int(stats["max_idx"]), int(stats["second_idx"])
    closed_close = float(stats["work"]["Close"].iloc[-1])
    live_df = bundle.get("df")
    close = float(live_df["Close"].iloc[-1]) if LIVE_PATTERN_SCORE and bundle.get("intraday") and live_df is not None and not live_df.empty else closed_close

    def zone(idx: int, label: str, color: str) -> Dict[str, Any]:
        if idx < 0 or idx >= len(centers):
            return {}
        low, high, center = float(bins[idx]), float(bins[idx + 1]), float(centers[idx])
        return {
            "label": label,
            "chart_color": color,
            "price_low": _num(low),
            "price_high": _num(high),
            "center_price": _num(center),
            "close_relation": kf._price_zone_relation(close, low, high),
            "close_distance_from_center_pct": _pct(close, center),
            "relative_strength_pct": _num(profile[idx] / profile[max_idx] * 100) if profile[max_idx] > 0 else None,
        }

    def current_position() -> str:
        zones = []
        for idx in (max_idx, second_idx):
            if 0 <= idx < len(centers):
                zones.append((float(bins[idx]), float(bins[idx + 1])))
        if len(zones) < 2:
            return str(pattern.get("latest_position_relative_to_two_zones", "") or "")
        if close > max(z[1] for z in zones):
            return "收盤在兩大量區之上" if not bundle.get("intraday") else "現價在兩大量區之上"
        if close < min(z[0] for z in zones):
            return "收盤在兩大量區之下" if not bundle.get("intraday") else "現價在兩大量區之下"
        return "收盤在兩大量區之間" if not bundle.get("intraday") else "現價在兩大量區之間"

    def near_zones() -> List[Dict[str, Any]]:
        # 量達最大量價位 5 成以上的相鄰價位合併成一區；取收盤上下最近各一個（與兩大量區重疊的不列）
        cut = float(profile[max_idx]) * NEAR_ZONE_RATIO
        groups, cur = [], []
        for i in range(len(centers)):
            if profile[i] >= cut and profile[i] > 0:
                cur.append(i)
            elif cur:
                groups.append(cur)
                cur = []
        if cur:
            groups.append(cur)
        groups = [g for g in groups if max_idx not in g and second_idx not in g]
        below = [g for g in groups if float(bins[g[0]]) <= close]
        above = [g for g in groups if float(bins[g[0]]) > close]
        out = []
        for g in ([max(below, key=lambda g: bins[g[0]])] if below else []) + ([min(above, key=lambda g: bins[g[0]])] if above else []):
            out.append({"label": "近價大量區", "price_low": _num(float(bins[g[0]])), "price_high": _num(float(bins[g[-1] + 1])),
                        "relative_strength_pct": _num(max(profile[i] for i in g) / profile[max_idx] * 100)})
        return out

    recent_event = str(pattern.get("recent_maximum_zone_pattern", "") or "")
    return {
        "near_volume_zones": near_zones() if profile[max_idx] > 0 else [],
        "stock_code": code,
        "stock_name": name,
        "data_date": _fmt_date(bundle["df"].index[-1] if LIVE_PATTERN_SCORE and bundle.get("intraday") else plot_df.index[-1]),
        "analysis_window": {
            "start": _fmt_date(plot_df.index[0]),
            "end": _fmt_date(plot_df.index[-1]),
            "trading_days": int(len(plot_df)),
            "price_bins": 40,
        },
        "close": _num(close),
        "maximum_volume_zone": zone(max_idx, "最大量區", "紅色"),
        "second_volume_zone": zone(second_idx, "第二大量區", "橘色"),
        "position_vs_two_zones": current_position(),
        "recent_maximum_zone_event": recent_event,
        **_event_flags(recent_event),
        "pattern_label": pattern.get("current_pattern_label", ""),
        "pattern_evidence": pattern.get("pattern_evidence", ""),
        "crossing_volume_character": pattern.get("crossing_volume_character", ""),
        "recent_swing_structure": pattern.get("recent_swing_structure", ""),
        "weekly_price_volume_relationship": pattern.get("weekly_price_volume_relationship", ""),
        "system_interpretation": pattern.get("neutral_zone_interpretation", ""),
        "algorithm_note": "大量區分布仍用近70根已收盤日K；盤中只更新現價相對量區位置，避免未收盤累計量扭曲成本區",
    }


# ============================================================
# Tool 4：個股權證分點（與週報 TOP5 同口徑）
# ============================================================

def _warrant_flow_frame(
    stock_code: str,
    days: int,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """抓取指定股票最近 N 個交易日的權證分點事件，並套用週報 TOP5 的排除規則。"""
    kf = core()
    code, name = _stock_identity(stock_code)
    days = max(1, min(int(days or 5), _env_int("WARRANT_FLOW_MAX_DAYS", 60)))

    def build() -> Dict[str, Any]:
        today = kf.get_taipei_today_ts()
        trading_dates = [
            pd.Timestamp(d).normalize()
            for d in kf._get_official_trading_dates(today - pd.Timedelta(days=days * 2 + 20), today)
        ]
        trading_dates = [d for d in trading_dates if d <= today]
        if not trading_dates:
            raise ToolDataError("交易日曆暫時無法取得")
        # 多抓一個交易日：盤中或盤後資料尚未發布時，仍能湊滿 N 個有資料的交易日。
        request_dates = trading_dates[-(days + 1):]
        started = time.perf_counter()
        try:
            events = kf.fetch_warrant_events_full_market(
                code, name, request_dates[0], request_dates[-1], cancel_event
            )
            record_api_event("MoneyDJFlow", status=200, latency=time.perf_counter() - started)
        except Exception:
            record_api_event("MoneyDJFlow", status=500, latency=time.perf_counter() - started)
            raise
        if events is None or events.empty:
            return {"flow": pd.DataFrame(), "window_dates": [], "latest_date": None}
        e = events.copy()
        e["Date"] = pd.to_datetime(e["Date"], errors="coerce").dt.normalize()
        e = e.dropna(subset=["Date"])
        latest = e["Date"].max()
        window_dates = [d for d in trading_dates if d <= latest][-days:]
        e = e[e["Date"].isin(window_dates)].copy()
        e["branch"] = e["branch"].map(kf.normalize_branch_name)
        if kf.HEDGE_FILTER_ENABLE:
            e, _ = kf.filter_out_market_maker_hedges(
                e, hedge_threshold=kf.HEDGE_FILTER_THRESHOLD, do_filter=True
            )
        flow = kf.filter_warrant_flow_excluding_issuer_market_makers(e)
        return {"flow": flow, "window_dates": window_dates, "latest_date": latest}

    bundle = _cached(f"warrant_{code}_{days}", TTL_WARRANT_SECONDS, build)
    return {"code": code, "name": name, "days": days, **bundle}


def _abcde_events_by_branch(stock_code: str, date_start: str, date_end: str) -> Tuple[Dict[str, List[Dict[str, str]]], str]:
    """回測 Sheet 的 ABCDE 事件（只涵蓋回測追蹤的分點）；失敗時回傳原因。"""
    try:
        result = query_google_sheet(
            "股票ABCDE查詢資料",
            stock_code=stock_code,
            date_start=date_start,
            date_end=date_end,
            columns=["事件代碼", "分點", "事件日", "目前狀態", "結果", "單日累積買進金額"],
            limit=SHEET_QUERY_MAX_ROWS,
        )
    except ToolDataError as exc:
        return {}, str(exc)
    grouped: Dict[str, List[Dict[str, str]]] = {}
    for row in result["rows"]:
        key = _normalize_branch(row.get("分點", ""))
        grouped.setdefault(key, []).append({
            "event": row.get("事件代碼", ""),
            "event_date": row.get("事件日", ""),
            "buy_amount": _money_text(core()._parse_number_like_value(row.get("單日累積買進金額", ""))),
            "status": row.get("目前狀態", ""),
            "result": row.get("結果", ""),
        })
    return grouped, ""


def _branch_rows(table: pd.DataFrame, side: str, flow: pd.DataFrame) -> List[Dict[str, Any]]:
    active_days = (
        flow.groupby("branch")["Date"].nunique().to_dict()
        if flow is not None and not flow.empty and "branch" in flow.columns
        else {}
    )
    rows = []
    for rank, (_, r) in enumerate(table.iterrows(), 1):
        branch = str(r.get("branch", "") or "")
        rows.append({
            "rank": rank,
            "side": side,
            "branch": branch,
            "net_amount": _num(r.get("net_amount"), 0),
            "net_amount_text": _money_text(r.get("net_amount")),
            "main_warrant_code": str(r.get("max_warrant_code", "") or ""),
            "main_warrant_name": str(r.get("max_warrant_name", "") or ""),
            "main_warrant_net_text": _money_text(r.get("max_warrant_amount")),
            "active_days": int(active_days.get(branch, 0)),
        })
    return rows


def get_warrant_branch(
    stock_code: str,
    days: int = 5,
    topn: int = WARRANT_TOPN,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """指定股票最近 N 日權證分點買賣超排行（預設 5 日，可 5／10／20）。

    重用 fetch_warrant_events_full_market（MoneyDJ 主來源，單一股票短區間），
    再套用 filter_warrant_flow_excluding_issuer_market_makers 與 top_branch_tables，
    與週報 TOP5 使用相同的排除規則。
    """
    kf = core()
    bundle = _warrant_flow_frame(stock_code, days, cancel_event)
    flow, window_dates = bundle["flow"], bundle["window_dates"]
    base = {
        "stock_code": bundle["code"],
        "stock_name": bundle["name"],
        "requested_trading_days": bundle["days"],
        "data_source": "MoneyDJ 權證分點（已排除發行商造市端、疑似對手單與券商總公司型分點，與週報TOP5同口徑）",
    }
    if flow is None or flow.empty or not window_dates:
        return {**base, "available": False, "reason": "查詢區間內沒有權證分點成交資料"}

    buy_top, sell_top = kf.top_branch_tables(flow, topn=max(1, int(topn)))
    period_start, period_end = _fmt_date(window_dates[0]), _fmt_date(window_dates[-1])
    abcde, abcde_error = _abcde_events_by_branch(bundle["code"], period_start, period_end)
    buy_rows = _branch_rows(buy_top, "買超", flow)
    sell_rows = _branch_rows(sell_top, "賣超", flow)
    for row in buy_rows + sell_rows:
        events = abcde.get(row["branch"])
        if events:
            row["abcde_events"] = events[:5]
    return {
        **base,
        "available": True,
        "period_start": period_start,
        "period_end": period_end,
        "actual_trading_days": len(window_dates),
        "latest_data_date": _fmt_date(bundle["latest_date"]),
        "total_buy_amount_text": _money_text(flow["buy_amount"].sum()),
        "total_sell_amount_text": _money_text(flow["sell_amount"].sum()),
        "total_net_amount": _num(flow["net_amount"].sum(), 0),
        "total_net_amount_text": _money_text(flow["net_amount"].sum()),
        "branch_count": int(flow["branch"].nunique()),
        "top_buy_branches": buy_rows,
        "top_sell_branches": sell_rows,
        "abcde_note": (
            "ABCDE 事件只涵蓋回測追蹤的分點（事件資料暫時無法取得）"
            if abcde_error
            else "ABCDE 事件只涵蓋回測追蹤的分點"
        ),
    }


# ============================================================
# Tool 5：分點歷史績效（勝率統計）
# ============================================================

_BRANCH_PERF_LOCK = threading.Lock()
_BRANCH_PERF_LOADED_AT = 0.0


def _read_branch_perf_df() -> pd.DataFrame:
    """重用 read_gsheet_branch_perf_df；超過 TTL 才強制重讀，避免長時間運行的 Bot 永遠用舊資料。"""
    global _BRANCH_PERF_LOADED_AT
    kf = core()
    with _BRANCH_PERF_LOCK:
        stale = time.time() - _BRANCH_PERF_LOADED_AT > TTL_BRANCH_PERF_SECONDS
        df = kf.read_gsheet_branch_perf_df(force_refresh=stale)
        _mark_cache(not stale)
        if df is None or df.empty:
            raise SheetUnavailableError("勝率統計讀取失敗或沒有資料")
        if stale:
            _BRANCH_PERF_LOADED_AT = time.time()
        return df


def _event_row_payload(row: pd.Series) -> Dict[str, Any]:
    kf = core()
    count = kf._parse_number_like_value(row.get("事件數", ""))
    return {
        "event_type": row.get("事件類型", ""),
        "event_count": _num(count, 0),
        "closed_count": _num(kf._parse_number_like_value(row.get("已出清筆數", "")), 0),
        "open_count": _num(kf._parse_number_like_value(row.get("未出清筆數", "")), 0),
        "win_count": _num(kf._parse_number_like_value(row.get("勝筆數", "")), 0),
        "loss_count": _num(kf._parse_number_like_value(row.get("敗筆數", "")), 0),
        "win_rate": row.get("勝率", ""),
        "avg_holding_days": row.get("平均持有天數", ""),
        "avg_return": row.get("平均報酬%", ""),
        "weighted_return": row.get("加權報酬%", ""),
        "total_buy_amount_text": _money_text(kf._parse_number_like_value(row.get("總買進金額", ""))),
        "small_sample": bool(count is not None and np.isfinite(count) and count < SMALL_SAMPLE_EVENTS),
    }


def get_branch_performance(branch_name: str, event_type: str = "") -> Dict[str, Any]:
    """分點歷史勝率、加權報酬率、事件數與平均持有天數；可指定 A~E 事件類型。"""
    kf = core()
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {
            "found": False,
            "query": branch_name,
            "candidates": candidates,
            "reason": "勝率統計找不到這個分點" if not candidates else "分點名稱有多個可能，請指定",
        }
    perf = _read_branch_perf_df()
    hit = perf[perf["branch"] == canonical]
    overall: Dict[str, Any] = {}
    if not hit.empty:
        r = hit.iloc[0]
        count = _num(r.get("event_count"), 0)
        overall = {
            "win_rate_pct": _num(r.get("win_rate")),
            "weighted_return_pct": _num(r.get("weighted_return")),
            "event_count": count,
            "avg_holding_days": _num(r.get("avg_holding_days"), 1),
            "holding_style": kf._describe_branch_holding_style(r.get("avg_holding_days")),
            "small_sample": bool(count is not None and count < SMALL_SAMPLE_EVENTS),
        }

    by_event: List[Dict[str, Any]] = []
    sheet_updated_at = ""
    try:
        table = read_sheet_table("勝率統計")
        sheet_updated_at = table["sheet_updated_at"]
        df = table["df"]
        if not df.empty and "分點" in df.columns:
            rows = df[df["分點"].map(kf.normalize_branch_name) == canonical]
            letter = _event_letter(event_type)
            for _, row in rows.iterrows():
                if letter and _event_letter(row.get("事件類型", "")) != letter:
                    continue
                by_event.append(_event_row_payload(row))
    except ToolDataError as exc:
        print(f"⚠️ Discord AI 勝率統計事件明細略過：{exc}")

    if not overall and not by_event:
        return {"found": False, "query": branch_name, "branch": canonical, "reason": "勝率統計沒有這個分點的資料"}
    return {
        "found": True,
        "branch": canonical,
        "requested_event_type": EVENT_TYPE_LABELS.get(_event_letter(event_type), ""),
        "overall_all_events": overall,
        "by_event_type": by_event,
        "data_source": "回測勝率統計",
        "sheet_updated_at": sheet_updated_at,
        "definition_note": "勝率含實際出清與持有滿60日後估值的事件；歷史勝率不代表未來結果",
        "small_sample_threshold": SMALL_SAMPLE_EVENTS,
    }


# ============================================================
# 高勝率分點 × 近期加碼（Python join）
# ============================================================

def get_high_winrate_branches_buying(
    stock_code: str,
    days: int = 5,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """近期買超分點與勝率統計 join，依勝率排序後只留下重要結果。"""
    kf = core()
    warrant = get_warrant_branch(stock_code, days=days, topn=WARRANT_JOIN_TOPN, cancel_event=cancel_event)
    if not warrant.get("available"):
        return {**warrant, "joined_branches": []}
    try:
        perf = _read_branch_perf_df()
    except ToolDataError as exc:
        return {
            **{k: warrant[k] for k in ("stock_code", "stock_name", "period_start", "period_end", "latest_data_date")},
            "available": False,
            "reason": f"近期分點資料已取得，但{exc}",
            "top_buy_branches": warrant["top_buy_branches"][:WARRANT_TOPN],
        }
    perf_map = {str(r["branch"]): r for _, r in perf.iterrows()}
    joined, unmatched = [], []
    for row in warrant["top_buy_branches"]:
        p = perf_map.get(row["branch"])
        if p is None:
            unmatched.append(row["branch"])
            continue
        count = _num(p.get("event_count"), 0)
        win_rate = _num(p.get("win_rate"))
        joined.append({
            **{k: row[k] for k in ("rank", "branch", "net_amount_text", "main_warrant_name", "active_days")},
            **({"abcde_events": row["abcde_events"]} if row.get("abcde_events") else {}),
            "historical_win_rate_pct": win_rate,
            "historical_weighted_return_pct": _num(p.get("weighted_return")),
            "historical_event_count": count,
            "avg_holding_days": _num(p.get("avg_holding_days"), 1),
            "holding_style": kf._describe_branch_holding_style(p.get("avg_holding_days")),
            "is_high_win_rate": bool(win_rate is not None and win_rate >= HIGH_WIN_RATE_PCT),
            "small_sample": bool(count is not None and count < SMALL_SAMPLE_EVENTS),
        })
    joined.sort(key=lambda x: (-(x["historical_win_rate_pct"] or 0), x["rank"]))
    return {
        "stock_code": warrant["stock_code"],
        "stock_name": warrant["stock_name"],
        "available": True,
        "period_start": warrant["period_start"],
        "period_end": warrant["period_end"],
        "actual_trading_days": warrant["actual_trading_days"],
        "latest_data_date": warrant["latest_data_date"],
        "high_win_rate_threshold_pct": HIGH_WIN_RATE_PCT,
        "small_sample_threshold": SMALL_SAMPLE_EVENTS,
        "buy_branches_checked": len(warrant["top_buy_branches"]),
        "joined_branches": joined[:10],
        "high_win_rate_count": sum(1 for x in joined if x["is_high_win_rate"]),
        "branches_without_history": unmatched[:10],
        "data_source": "近期買超：權證分點（週報同口徑）；歷史勝率：回測勝率統計",
        "definition_note": "「加碼」指查詢區間內權證淨買超；高勝率門檻為歷史勝率 ≥ 門檻值，不代表這次一定成功",
    }


# ============================================================
# 分點近期買賣（回測 Sheet：近10日分點買賣明細）
# ============================================================

def _latest_snapshot(df: pd.DataFrame, date_column: str = "統計日期") -> Tuple[pd.DataFrame, str]:
    """同一張表若累積多個統計日，只取最新一期。"""
    if df.empty or date_column not in df.columns:
        return df, ""
    dates = df[date_column].map(_parse_sheet_date)
    latest = dates.dropna().max() if dates.notna().any() else None
    if latest is None:
        return df, ""
    return df[dates == latest], _fmt_date(latest)


def get_branch_recent_trades(branch_name: str, stock_code: str = "", limit: int = 10) -> Dict[str, Any]:
    """指定分點近10日在各標的的權證買賣（讀回測 Sheet，不重抓全市場）。"""
    kf = core()
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    table = read_sheet_table("快取_近10日分點買賣明細")
    df = table["df"]
    if df.empty or "分點" not in df.columns:
        raise SheetUnavailableError("近10日分點買賣明細沒有資料")
    rows = df[(df["分點"].map(kf.normalize_branch_name) == canonical)
              | (df.get("分點名稱", pd.Series([""] * len(df))).map(kf.normalize_branch_name) == canonical)]
    rows, snapshot_date = _latest_snapshot(rows)
    if stock_code:
        code = kf._normalize_stock_name_code_key(stock_code)
        rows = rows[rows["標的股"].map(kf._normalize_stock_name_code_key) == code]
    period = rows["統計期間"].iloc[0] if not rows.empty and "統計期間" in rows.columns else ""

    def amount(row: pd.Series, column: str) -> float:
        value = kf._parse_number_like_value(row.get(column, ""))
        return float(value) if np.isfinite(value) else 0.0

    def item(row: pd.Series) -> Dict[str, Any]:
        return {
            "stock_code": row.get("標的股", ""),
            "stock_name": row.get("標的名稱", ""),
            "direction": row.get("買賣方向", ""),
            "net_amount_text": _money_text(row["_net"]),
            "buy_amount_text": _money_text(amount(row, "近10日買進金額")),
            "sell_amount_text": _money_text(amount(row, "近10日賣出金額")),
            "warrant_count": row.get("涉及權證檔數", ""),
            "stock_10d_change": row.get("標的10日漲跌幅%", ""),
            "warrant_return": row.get("用於勝率報酬%", ""),
            "judgement": row.get("判定", ""),
        }

    # 「近10日淨賣超金額」只是淨買超金額取負號，買賣方向一律以淨買超金額正負判斷。
    buy_items: List[Dict[str, Any]] = []
    sell_items: List[Dict[str, Any]] = []
    if not rows.empty:
        rows = rows.assign(_net=rows.apply(lambda r: amount(r, "近10日淨買超金額"), axis=1))
        buy_items = [item(r) for _, r in rows[rows["_net"] > 0].sort_values("_net", ascending=False).head(limit).iterrows()]
        sell_items = [item(r) for _, r in rows[rows["_net"] < 0].sort_values("_net").head(limit).iterrows()]

    branch_stats: Dict[str, Any] = {}
    if not rows.empty:
        first = rows.iloc[0]
        branch_stats = {
            "win_rate_10d": first.get("分點近10日勝率", ""),
            "win_count_10d": first.get("分點近10日勝筆數", ""),
            "loss_count_10d": first.get("分點近10日敗筆數", ""),
            "weighted_return_10d": first.get("分點近10日加權平均報酬%", ""),
        }
    recent_events: List[Dict[str, str]] = []
    try:
        start = (_taipei_now() - timedelta(days=30)).strftime("%Y/%m/%d")
        events = query_google_sheet(
            "股票ABCDE查詢資料",
            branch=canonical,
            stock_code=stock_code,
            date_start=start,
            columns=["事件代碼", "標的股", "標的名稱", "事件日", "目前狀態", "結果", "單日累積買進金額"],
            limit=10,
        )
        recent_events = events["rows"]
    except ToolDataError as exc:
        print(f"⚠️ Discord AI 分點近期 ABCDE 事件略過：{exc}")
    return {
        "found": True,
        "branch": canonical,
        "snapshot_date": snapshot_date,
        "period": period,
        "stock_filter": stock_code,
        "net_buy_stocks": buy_items,
        "net_sell_stocks": sell_items,
        "branch_10d_stats": branch_stats,
        "recent_abcde_events_30d": recent_events,
        "data_source": "近10日分點買賣明細與 ABCDE 事件（只涵蓋回測追蹤的分點）",
        "definition_note": "近10日勝率為10日窗口定義，與勝率統計的歷史勝率不同",
        "sheet_updated_at": table["sheet_updated_at"],
    }


# ============================================================
# 分點 × 股票歷史事件
# ============================================================

ALL_EVENTS_SHOWN = 30


def get_branch_stock_history(branch_name: str, stock_code: str, limit: int = 15) -> Dict[str, Any]:
    """分點在指定股票的 ABCDE 歷史事件，並依回測「結果」欄統計勝敗筆數。"""
    kf = core()
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    code, name = _stock_identity(stock_code)
    table = read_sheet_table("股票ABCDE查詢資料")
    df = table["df"]
    if df.empty:
        raise SheetUnavailableError("股票ABCDE查詢資料沒有資料")
    rows = df[(df["分點"].map(kf.normalize_branch_name) == canonical)
              & (df["標的股"].map(kf._normalize_stock_name_code_key) == code)].copy()
    rows["_date"] = rows["事件日"].map(_parse_sheet_date)
    rows = rows.sort_values("_date", ascending=False, na_position="last")

    results = rows["結果"].astype(str).str.strip() if "結果" in rows.columns else pd.Series(dtype=str)
    closed_returns = [
        kf._parse_percent_like_value(v, ratio_if_small=False)
        for v in rows.get("出清獲利%", pd.Series(dtype=str))
    ]
    closed_returns = [v for v in closed_returns if np.isfinite(v)]
    holding = [kf._parse_number_like_value(v) for v in rows.get("持有天數", pd.Series(dtype=str))]
    holding = [v for v in holding if np.isfinite(v)]
    columns = ["事件代碼", "事件日", "目前狀態", "結果", "單日累積買進金額", "出清日", "出清獲利%", "持有天數"]
    events = []
    for _, row in rows.head(limit).iterrows():
        record = _compact_row(row, [c for c in columns if c in rows.columns])
        if "單日累積買進金額" in record:
            record["單日累積買進金額"] = _money_text(kf._parse_number_like_value(record["單日累積買進金額"]))
        events.append(record)
    total = int(len(rows))
    # 全部 A～E 事件（不限 K 線 70 日）：含權證清單與目前狀態；讀已快取的事件表，不另打 API
    all_events: List[Dict[str, Any]] = []
    all_total = all_open = 0
    try:
        event_rows = load_abcde_event_rows()["events"]
        mine = event_rows[(event_rows["branch"] == canonical) & (event_rows["stock_code"] == code)].sort_values("event_date")
        all_total = int(len(mine))
        all_open = sum(1 for _, r in mine.iterrows() if not str(_event_state(r)).startswith("出清"))
        for _, r in mine.tail(ALL_EVENTS_SHOWN).iterrows():         # 圖上最多列最近 30 筆，統計用全部
            all_events.append({"event": r["event_code"], "date": _fmt_date(r["event_date"]),
                               "buy_amount_text": _money_text(r["buy_amount"]),
                               "warrants": [f"{c} {n}".strip() for c, n in _warrant_items(r)],
                               "state": _event_state(r), "result_return_pct": _num(r.get("result_return"))})
    except ToolDataError:
        all_events = []
    return {
        "all_events": all_events, "all_events_total": all_total, "all_events_open": all_open,
        "found": True,
        "branch": canonical,
        "stock_code": code,
        "stock_name": name,
        "event_total": total,
        "result_counts_from_sheet": {
            "勝": int((results == "勝").sum()),
            "敗": int((results == "敗").sum()),
            "平手": int((results == "平手").sum()),
            "未出清": int((results == "未出清").sum()),
        },
        "closed_return_samples": len(closed_returns),
        "closed_return_avg_pct": _num(float(np.mean(closed_returns))) if closed_returns else None,
        "avg_holding_days": _num(float(np.mean(holding)), 1) if holding else None,
        "small_sample": total < SMALL_SAMPLE_EVENTS,
        "latest_events": events,
        "data_source": "回測 ABCDE 事件",
        "definition_note": "勝敗筆數直接採用回測結果欄；出清獲利平均為已出清事件的簡單平均，非加權報酬",
        "sheet_updated_at": table["sheet_updated_at"],
    }


# ============================================================
# 近10日分點勝率排行
# ============================================================

def get_branch_winrate_rank(limit: int = 10) -> Dict[str, Any]:
    """回測 Sheet 的近10日分點勝率排行（最新一期）。"""
    table = read_sheet_table("快取_近10日分點勝率排行")
    df, snapshot_date = _latest_snapshot(table["df"])
    if df.empty:
        raise SheetUnavailableError("近10日分點勝率排行沒有資料")
    columns = ["排名", "分點", "近10日勝率", "近10日勝筆數", "近10日敗筆數", "近10日統計筆數", "近10日加權平均報酬%", "主要交易標的"]
    rank = pd.to_numeric(df.get("排名", pd.Series(dtype=str)), errors="coerce")
    df = df.assign(_rank=rank).sort_values("_rank", na_position="last")
    rows = [_compact_row(r, [c for c in columns if c in df.columns]) for _, r in df.head(max(1, min(limit, 30))).iterrows()]
    return {
        "snapshot_date": snapshot_date,
        "period": df["統計期間"].iloc[0] if "統計期間" in df.columns else "",
        "rows": rows,
        "data_source": "近10日分點勝率排行（只涵蓋回測追蹤的分點）",
        "definition_note": "近10日勝率為10日窗口定義，樣本少時波動大",
        "sheet_updated_at": table["sheet_updated_at"],
    }


# ============================================================
# Tool 6：近期新聞
# ============================================================

def _news_date(value: Any) -> str:
    try:
        ts = pd.Timestamp(pd.to_datetime(str(value), utc=True))
    except (TypeError, ValueError):
        return str(value or "")
    if pd.isna(ts):
        return str(value or "")
    return ts.tz_convert("Asia/Taipei").strftime("%Y/%m/%d")


def _cnyes_html_to_text(value: str) -> str:
    """鉅亨文章內容是一小段 HTML：只對這段做簡單去標籤（不掃整個網頁，避免長時間佔住 GIL 卡住 Discord 心跳）。"""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", str(value or ""))
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</tr>|</h\d>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t　\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


_RSC_PUSH_MARK = 'self.__next_f.push([1,'
_RSC_TEXT_ROW_RE = re.compile(r'(?:^|\n)([0-9a-z]+):T([0-9a-f]+),')


def _cnyes_rsc_article_html(page: str) -> str:
    """鉅亨文章頁（Next.js App Router）：內文在 self.__next_f.push 的文字列（id:T長度,內容）。

    只用 str.find＋json raw_decode 解出字串（C 實作，單頁約數毫秒），不對整頁跑複雜正規式。
    同頁另有 JSON-LD 文字列（以 { 開頭），略過；取剩下最長的一段。長度單位是 UTF-8 位元組。
    """
    decoder = json.JSONDecoder()
    chunks, pos = [], 0
    while True:
        index = page.find(_RSC_PUSH_MARK, pos)
        if index < 0:
            break
        try:
            value, pos = decoder.raw_decode(page, index + len(_RSC_PUSH_MARK))
        except ValueError:
            break
        if isinstance(value, str):
            chunks.append(value)
    joined = "".join(chunks)
    best = ""
    for match in _RSC_TEXT_ROW_RE.finditer(joined):
        size = int(match.group(2), 16)
        segment = joined[match.end(): match.end() + size].encode("utf-8")[:size].decode("utf-8", errors="ignore")
        if segment.lstrip().startswith("{"):
            continue
        if len(segment) > len(best):
            best = segment
    return html.unescape(best)


def _code_in_title(code: str, title: str) -> bool:
    """代號要是獨立的數字：「2330萬元」「12330」「2330年」「2330點」不算提到 2330。"""
    return bool(re.search(rf"(?<![\d.,]){re.escape(code)}(?![\d.,]|\s*(?:萬|億|元|年|張|點|%|％))", title))


def fetch_cnyes_article_text(news_id: str) -> str:
    """鉅亨文章內文；找不到時退回頁面 meta description。"""
    kf = core()
    response = kf.get_thread_session().get(
        CNYES_NEWS_PAGE_URL.format(news_id),
        headers={"User-Agent": kf.HDR["User-Agent"], "Accept": "text/html"},
        timeout=(4, NEWS_ARTICLE_TIMEOUT),
    )
    response.raise_for_status()
    page = response.text
    content = _cnyes_html_to_text(_cnyes_rsc_article_html(page))
    match = re.search(r'<meta[^>]+name="description"[^>]+content="([^"]*)"', page[:30000])
    description = html.unescape(match.group(1)).strip() if match else ""
    # 內文是表格時（例如 FactSet 預估），導言只在 description，補在前面。
    if description and description[:20] not in content:
        content = (description + "\n" + content).strip()
    return content


_FILING_META_RE = re.compile(r"^(第\d+款|公司代號|公司名稱|發言日期|發言時間|發言人|發言人職稱|發言人電話|符合條款)")
_FILING_EMPTY_VALUES = {"不適用", "無", "NA", "N/A", "none", "None"}


def _compact_filing_text(text: str) -> str:
    """公司重大訊息公告：拿掉制式抬頭（公司代號、發言人…），並把「1.欄位名稱:值」逐項分段，
    值是空的或「不適用／無」的整項拿掉，讓金額、交易對象等重點不被截掉，也不留下沒有內容的欄位名稱。"""
    head: List[str] = []
    items: List[List[str]] = []
    for raw in str(text or "").split("\n"):
        line = raw.strip()
        if not line or _FILING_META_RE.match(line):
            continue
        if re.match(r"^\d{1,2}[.．、]", line):
            items.append([line])
        elif items:
            items[-1].append(line)
        else:
            head.append(line)
    kept = list(head)
    for item in items:
        block = "\n".join(item)
        parts = re.split(r"[:：]", block, maxsplit=1)
        value = parts[1].strip(" \n。") if len(parts) == 2 else ""
        if len(parts) == 2 and (not value or value in _FILING_EMPTY_VALUES):
            continue
        kept.append(block)
    return "\n".join(kept)


def fetch_cnyes_news(code: str, name: str) -> List[Dict[str, Any]]:
    """鉅亨網新聞搜尋 API（用股票代號查），只留標題／標籤明確提到本公司、且在回看天數內的新聞，前幾篇抓內文。"""
    kf = core()
    response = kf.get_thread_session().get(
        CNYES_SEARCH_URL,
        params={"q": code, "limit": 30, "page": 1},
        headers={"User-Agent": kf.HDR["User-Agent"], "Accept": "application/json"},
        timeout=(4, 8),
    )
    response.raise_for_status()
    raw_items = ((response.json() or {}).get("data") or {}).get("items") or []
    cutoff = time.time() - NEWS_LOOKBACK_DAYS * 86400
    picked = []
    for item in raw_items:
        # 搜尋 API 的標題會帶 <mark> 高亮標籤，先去掉。
        title = re.sub(r"<[^>]+>", "", html.unescape(str(item.get("title", "") or ""))).strip()
        item["title"] = title
        published = float(item.get("publishAt") or 0)
        tags = " ".join(str(t) for t in item.get("keywordForTag") or [])
        related = name in title or _code_in_title(code, title) or name in tags or f"TWS:{code}:STOCK" in json.dumps(item, ensure_ascii=False)
        if not title or not item.get("newsId") or published < cutoff or not related:
            continue
        picked.append(item)
        if len(picked) >= NEWS_CNYES_MAX_ITEMS:
            break
    # 內文並行抓取；整批有總時限，逾時的直接放棄（不等待），不拖住回答。
    from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
    pool = ThreadPoolExecutor(max_workers=max(1, NEWS_CNYES_BODY_ITEMS), thread_name_prefix="ace-cnyes")
    futures = {str(item["newsId"]): pool.submit(fetch_cnyes_article_text, str(item["newsId"]))
               for item in picked[:NEWS_CNYES_BODY_ITEMS]}
    futures_wait(list(futures.values()), timeout=NEWS_BODY_BATCH_TIMEOUT)
    pool.shutdown(wait=False, cancel_futures=True)
    articles = []
    for item in picked:
        news_id = str(item["newsId"])
        future = futures.get(news_id)
        content = ""
        if future is not None and future.done():
            try:
                content = future.result()
            except Exception as exc:  # 單篇失敗只少內文
                print(f"⚠️ 鉅亨新聞內文略過：{news_id}｜{type(exc).__name__}: {exc}", flush=True)
        summary = _cnyes_html_to_text(item.get("summary") or "")
        if content and re.match(r"^[^:：]{1,12}[:：]本公司", item["title"]):
            content = _compact_filing_text(content)
        articles.append({
            "date": datetime.fromtimestamp(float(item["publishAt"]), TAIPEI_TZ).strftime("%Y/%m/%d"),
            "title": item["title"].strip(),
            "source": "鉅亨網",
            "summary": _truncate_sentences(summary, NEWS_SUMMARY_MAX_CHARS),
            "content": _truncate_sentences(content, NEWS_CONTENT_MAX_CHARS) if content else "",
            "content_source": "鉅亨網原文" if content else "僅標題",
            "url": CNYES_NEWS_PAGE_URL.format(news_id),
            "event_key": f"cnyes_{news_id}",
        })
    return articles


def get_recent_news(stock_code: str, limit: int = NEWS_MAX_ITEMS, days: Optional[int] = None) -> Dict[str, Any]:
    """近期公司新聞：鉅亨網（有內文）優先，再補既有六來源新聞標題；不抓一般網站原文（曾卡住 Discord 心跳）。"""
    kf = core()
    code, name = _stock_identity(stock_code)
    if not name:
        raise ToolDataError(f"查不到 {code} 的公司名稱，無法安全比對新聞")

    def build() -> Dict[str, Any]:
        cached_points = kf._load_gsheet_news_points_cache_for_display(code, name, allow_stale=False)
        cnyes: List[Dict[str, Any]] = []
        # 10-07：鉅亨與六來源同時抓（原本先等鉅亨，內文逾時白等 6 秒）
        from concurrent.futures import ThreadPoolExecutor
        cnyes_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ace-cnyes-search") if NEWS_CNYES_ENABLE else None
        cnyes_future = cnyes_pool.submit(fetch_cnyes_news, code, name) if cnyes_pool else None
        others = []
        try:
            articles = kf.fetch_multi_source_news_articles(code, name, max_items=kf.NEWS_GOOGLE_MAX_ITEMS)
            articles = kf._dedupe_news_articles_by_event(list(articles or []), code, name, log_label="Discord AI 新聞")
        except Exception as exc:
            print(f"⚠️ {code} 六來源新聞略過：{type(exc).__name__}: {exc}", flush=True)
            articles = []
        if cnyes_future is not None:
            try:
                cnyes = cnyes_future.result(timeout=NEWS_BODY_BATCH_TIMEOUT + 8)
            except Exception as exc:  # 鉅亨失敗時仍有六來源標題
                print(f"⚠️ {code} 鉅亨新聞略過：{type(exc).__name__}: {exc}", flush=True)
            cnyes_pool.shutdown(wait=False, cancel_futures=True)
        seen = [a["title"][:14] for a in cnyes]
        for article in articles:
            title = kf._clean_news_title(article.get("title", ""))
            description = kf._normalize_news_text(article.get("description", ""))
            if not title or kf._is_price_only_news_without_fundamentals(f"{title} {description}"):
                continue
            if any(prefix and prefix in title for prefix in seen):
                continue
            seen.append(title[:14])
            # RSS 摘要常常只是「標題＋媒體名」，跟標題重複時不當內容。
            detail = "" if not description or description.startswith(title[:14]) else description
            others.append({
                "date": _news_date(article.get("published", "")),
                "title": title,
                "source": str(article.get("source", "") or ""),
                "summary": _truncate_sentences(detail, NEWS_SUMMARY_MAX_CHARS),
                "content": _truncate_sentences(detail, NEWS_CONTENT_MAX_CHARS),
                "content_source": "RSS 摘要" if detail else "僅標題",
                "url": str(article.get("url", "") or ""),
                "event_key": kf._news_article_event_key(article, code, name),
            })
        with_body = [a for a in cnyes if a["content"]]
        articles_all = with_body + [a for a in cnyes if not a["content"]] + others
        if days is not None:
            since = pd.Timestamp(taipei_now().date()) - pd.Timedelta(days=max(1, min(250, int(days))) - 1)
            articles_all = [a for a in articles_all if pd.notna(pd.to_datetime(a.get("date"), errors="coerce"))
                            and since <= pd.Timestamp(a["date"]).tz_localize(None).normalize() <= pd.Timestamp(taipei_now().date())]
            cached_points = []
        items = articles_all[:max(1, int(limit))]
        print(f"📰 {code} 新聞｜鉅亨 {len(cnyes)} 篇（有內文 {len(with_body)} 篇）｜六來源標題 {len(others)} 篇｜採用 {len(items)} 篇", flush=True)
        return {
            "stock_code": code,
            "stock_name": name,
            "source_type": "鉅亨網新聞搜尋（含內文）＋既有六來源新聞標題（公司主體過濾＋事件去重）",
            "summary_points": list(cached_points or [])[:3],
            "summary_points_source": "週報當日新聞重點快取（已通過既有 grounding 驗證）" if cached_points else "",
            "articles": items,
        }

    data = _cached(f"news_{code}_{days}_{limit}", TTL_NEWS_SECONDS, build)
    data = dict(data, requested_days=days, coverage_note="僅列來源實際取得的新聞；不代表指定期間全部新聞均已涵蓋",
                actual_dates=sorted({a.get("date") for a in data.get("articles", []) if a.get("date")}))
    return {**data, "available": bool(data["summary_points"] or data["articles"])}


# ============================================================
# A/B/C/D/E 事件別績效（本週精選／AI 專用；週報仍只讀全部合併列）
# ============================================================
#
# 事件定義的唯一來源是回測程式 warrant_backtest_moneydj.py：
#   AMOUNT_CLASS_SPECS + classify_amount_class() + build_amount_class_events()
#   事件單位＝同分點 × 同標的 × 同一天；依當日權證買進金額合計分級，
#   A 100～160萬、B 160～250萬、C 250～500萬、D 500～1000萬、E ≥1000萬（區間互斥）。
# 這裡不重新判斷事件，只讀回測輸出的 A_～E_ 工作表與勝率統計。

EVENT_CODES: Tuple[str, ...] = ("A", "B", "C", "D", "E")
EVENT_PRIOR_STRENGTH = _env_float("DISCORD_AI_EVENT_PRIOR_STRENGTH", 20.0)
WINRATE_FLAT_BAND_PCT = max(_env_float("WINRATE_FLAT_BAND_PCT", 0.0), 0.0)
_SCOPE_PRIORITY = {"全分點": 0, "未標記舊資料": 1, "": 1, "精選五分點": 2}


def _pct_value(value: Any) -> Optional[float]:
    """「68.75%」「+3.04%」→ 68.75 / 3.04；「-」回傳 None。Sheet 的百分比欄一律帶 %，不做小數放大。"""
    number = core()._parse_percent_like_value(_clean_cell(value), ratio_if_small=False)
    return float(number) if np.isfinite(number) else None


def _count_value(value: Any) -> Optional[float]:
    number = core()._parse_number_like_value(_clean_cell(value))
    return float(number) if np.isfinite(number) else None


def _find_column(columns: List[str], exact: str = "", prefix: str = "", suffix: str = "") -> str:
    if exact and exact in columns:
        return exact
    for column in columns:
        if prefix and suffix and column.startswith(prefix) and column.endswith(suffix):
            return column
    return ""


_EVENT_PERF_REQUIRED_COLUMNS = ("分點", "事件類型", "事件數", "納入勝率筆數", "未納入勝率筆數", "勝筆數", "敗筆數", "勝率", "加權報酬%", "平均持有天數")


def read_branch_event_performance(prior_strength: float = EVENT_PRIOR_STRENGTH) -> Dict[str, Any]:
    """讀取「勝率統計」每個分點 × A～E 事件與全部合併列，並計算小樣本修正勝率。

    adjusted_win_rate 使用 Bayesian smoothing：
        (勝筆數 + 同事件全分點平均勝率 × prior_strength) / (納入勝率筆數 + prior_strength)
    - 勝筆數、納入勝率筆數直接取自回測輸出，不是估算。
    - 只有勝筆數欄缺少時，才用「勝率 × 納入勝率筆數」估算，並標記 win_count_estimated。
    - 未納入勝率（未出清且未滿估值天數）的事件不會被當成勝，另外保留 unresolved_count
      與 win_rate_if_unresolved_lost（把未納入事件全部視為敗的保守參考值）。
    """

    def build() -> Dict[str, Any]:
        kf = core()
        table = read_sheet_table("勝率統計")
        df = table["df"]
        columns = list(df.columns)
        missing = [c for c in _EVENT_PERF_REQUIRED_COLUMNS if c not in columns]
        if df.empty or "分點" in missing or "事件類型" in missing:
            raise SheetUnavailableError("勝率統計沒有可解析的分點／事件類型資料")
        forced_col = _find_column(columns, prefix="滿", suffix="估值筆數")
        revised_col = _find_column(columns, exact="修正勝率")

        branches: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # pooled 需保留 Sheet 內既有的複合事件 key（例如 A+C），不能只預建 A～E。
        pooled: Dict[str, List[float]] = {}
        for _, row in df.iterrows():
            event_label = _clean_cell(row.get("事件類型", ""))
            code = _event_key(event_label)
            branch = kf.normalize_branch_name(row.get("分點", ""))
            if not code or not branch:
                continue
            included = _count_value(row.get("納入勝率筆數", "")) or 0.0
            raw = _pct_value(row.get("勝率", ""))
            wins = _count_value(row.get("勝筆數", ""))
            estimated = False
            if wins is None and raw is not None:
                wins = round(raw / 100.0 * included)  # 估算：Sheet 缺勝筆數欄時才使用
                estimated = True
            record = {
                "event_type": event_label,
                "event_count": _count_value(row.get("事件數", "")) or 0.0,
                "closed_count": _count_value(row.get("已出清筆數", "")),
                "open_count": _count_value(row.get("未出清筆數", "")),
                "forced_valuation_count": _count_value(row.get(forced_col, "")) if forced_col else None,
                "included_count": included,
                "unresolved_count": _count_value(row.get("未納入勝率筆數", "")) or 0.0,
                "win_count": wins,
                "loss_count": _count_value(row.get("敗筆數", "")),
                "flat_count": _count_value(row.get("平手筆數", "")),
                "raw_win_rate": raw,
                "win_count_estimated": estimated,
                "avg_return": _pct_value(row.get("平均報酬%", "")),
                "weighted_return": _pct_value(row.get("加權報酬%", "")),
                "avg_holding_days": _count_value(row.get("平均持有天數", "")),
                "total_buy_amount": _count_value(row.get("總買進金額", "")),
                "sheet_revised_win_rate": _pct_value(row.get(revised_col, "")) if revised_col else None,
            }
            branches.setdefault(branch, {})[code] = record
            if wins is not None and included > 0:
                bucket = pooled.setdefault(code, [0.0, 0.0])
                bucket[0] += wins
                bucket[1] += included

        priors = {
            code: round(w / n * 100.0, 2) if n > 0 else 50.0
            for code, (w, n) in pooled.items()
        }
        k = max(0.0, float(prior_strength))
        for records in branches.values():
            for code, rec in records.items():
                prior = priors.get(code, 50.0)
                wins, included = rec["win_count"], rec["included_count"]
                if wins is None:
                    rec["adjusted_win_rate"] = None
                else:
                    rec["adjusted_win_rate"] = round((wins + prior / 100.0 * k) / (included + k) * 100.0, 2) if included + k > 0 else None
                denominator = included + rec["unresolved_count"]
                rec["win_rate_if_unresolved_lost"] = round(wins / denominator * 100.0, 2) if wins is not None and denominator > 0 else None
                rec["unresolved_ratio"] = round(rec["unresolved_count"] / rec["event_count"], 4) if rec["event_count"] else None
                rec["prior_win_rate"] = prior
        return {
            "branches": branches,
            "priors": priors,
            "prior_strength": k,
            "missing_columns": missing + ([] if forced_col else ["滿N日估值筆數"]),
            "sheet_updated_at": table["sheet_updated_at"],
        }

    return _cached(f"branch_event_perf_{prior_strength:g}", TTL_BRANCH_PERF_SECONDS, build)


def _event_perf_payload(branch: str, code: str, rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "branch": branch,
        "event_type": code,
        "event_label": rec.get("event_type", ""),
        "raw_win_rate": rec.get("raw_win_rate"),
        "adjusted_win_rate": rec.get("adjusted_win_rate"),
        "prior_win_rate": rec.get("prior_win_rate"),
        "event_count": _num(rec.get("event_count"), 0),
        "included_count": _num(rec.get("included_count"), 0),
        "unresolved_count": _num(rec.get("unresolved_count"), 0),
        "win_count": _num(rec.get("win_count"), 0),
        "loss_count": _num(rec.get("loss_count"), 0),
        "win_count_estimated": rec.get("win_count_estimated", False),
        "win_rate_if_unresolved_lost": rec.get("win_rate_if_unresolved_lost"),
        "weighted_return": rec.get("weighted_return"),
        "avg_holding_days": rec.get("avg_holding_days"),
        "small_sample": bool((rec.get("included_count") or 0) < SMALL_SAMPLE_EVENTS),
    }


def get_branch_event_performance(branch_name: str, event_type: str = "") -> Dict[str, Any]:
    """分點 × 指定事件（或 A～E 全部）的原始勝率、修正勝率、樣本數與加權報酬。"""
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    data = read_branch_event_performance()
    records = data["branches"].get(canonical)
    if not records:
        return {"found": False, "branch": canonical, "reason": "勝率統計沒有這個分點"}
    meta = {
        "adjusted_method": f"Bayesian smoothing：(勝筆數 + 同事件全分點平均勝率 × {data['prior_strength']:g}) ÷ (納入勝率筆數 + {data['prior_strength']:g})",
        "definition_note": "勝率分母＝已出清＋持有滿估值天數事件；未納入勝率事件另列 unresolved_count，不計入勝",
        "missing_columns": data["missing_columns"],
        "sheet_updated_at": data["sheet_updated_at"],
    }
    event_key = _event_key(event_type)
    overall = records.get("overall")
    if event_key and event_key != "overall":
        rec = records.get(event_key)
        if not rec:
            return {"found": False, "branch": canonical, "event_type": event_key, "reason": f"勝率統計沒有 {event_key} 事件資料"}
        return {
            "found": True,
            **_event_perf_payload(canonical, event_key, rec),
            "overall_background": _event_perf_payload(canonical, "overall", overall) if overall else {},
            **meta,
        }
    event_keys = [k for k in records.keys() if k != "overall"]
    return {
        "found": True,
        "branch": canonical,
        **{code: _event_perf_payload(canonical, code, records[code]) for code in event_keys},
        "overall": _event_perf_payload(canonical, "overall", overall) if overall else {},
        **meta,
    }


def _amount_or_zero(value: Any) -> float:
    """金額欄位可能是空字串或 NaN；NaN 是 truthy，直接用 `or` 會把 NaN 傳下去。"""
    number = _count_value(value) if isinstance(value, str) else _num(value)
    try:
        number = float(number)
    except (TypeError, ValueError):
        return 0.0
    return number if number == number and number > 0 else 0.0


def load_abcde_event_rows() -> Dict[str, Any]:
    """讀取回測輸出的 A_～E_ 事件表，整理成單一 DataFrame（同事件跨資料範圍去重，全分點優先）。

    completed / unresolved 判定：
    - 出清獲利% 有值 → completed（實際出清）
    - 否則勝率結算報酬% 有值 → completed（持有滿估值天數的估值結果）
    - 兩者皆無 → unresolved，不算勝、也不刪除
    """

    def build() -> Dict[str, Any]:
        kf = core()
        frames, errors = [], []
        try:
            prefetch_sheet_tables(list(AMOUNT_CLASS_SHEETS.values()) + ["每日賣出明細"])   # 一次讀 6 張
        except Exception as exc:
            print(f"⚠️ 事件表批次讀取略過｜{type(exc).__name__}: {exc}", flush=True)
        for code, title in AMOUNT_CLASS_SHEETS.items():
            try:
                df = read_sheet_table(title)["df"]
            except ToolDataError as exc:
                errors.append(f"{title}：{exc}")
                continue
            if df.empty:
                continue
            frame = pd.DataFrame({
                "scope": df.get("資料範圍", pd.Series([""] * len(df))).map(_clean_cell),
                "event_code": df.get("事件類型", pd.Series([code] * len(df))).map(lambda v, c=code: _event_letter(v) or c),
                "branch": df["分點"].map(kf.normalize_branch_name),
                "stock_code": df["標的股"].map(kf._normalize_stock_name_code_key),
                "event_date": df["事件日"].map(_parse_sheet_date),
                "buy_amount": df.get("單日累積買進金額", pd.Series([""] * len(df))).map(_count_value),
                "lots": df.get("買超張數", pd.Series([""] * len(df))).map(_count_value),
                "warrant_count": df.get("涵蓋權證數", pd.Series([""] * len(df))).map(_count_value),
                "warrant_list": df.get("權證清單", pd.Series([""] * len(df))).map(_clean_cell),
                "max_single_warrant": df.get("最大單筆權證", pd.Series([""] * len(df))).map(_clean_cell),
                "max_single_amount": df.get("最大單筆金額", pd.Series([""] * len(df))).map(_count_value),
                "reduce_date": df.get("減碼日", pd.Series([""] * len(df))).map(_parse_sheet_date),
                # 事件表同一列就有賣出金額，出清／減碼不必再去跟「每日賣出明細」對帳。
                "reduce_amount": df.get("減碼賣出金額", pd.Series([""] * len(df))).map(_count_value),
                "exit_amount": df.get("出清賣出金額", pd.Series([""] * len(df))).map(_count_value),
                "exit_date": df.get("出清日", pd.Series([""] * len(df))).map(_parse_sheet_date),
                "exit_return": df.get("出清獲利%", pd.Series([""] * len(df))).map(_pct_value),
                "settle_method": df.get("勝率結算方式", pd.Series([""] * len(df))).map(_clean_cell),
                "settle_return": df.get("勝率結算報酬%", pd.Series([""] * len(df))).map(_pct_value),
                "holding_days": df.get("持有天數", pd.Series([""] * len(df))).map(_count_value),
            })
            frames.append(frame)
        if not frames:
            raise SheetUnavailableError("A～E 事件表都無法讀取" + (f"（{'；'.join(errors)}）" if errors else ""))
        events = pd.concat(frames, ignore_index=True)
        events = events.dropna(subset=["event_date"])
        events = events[(events["branch"] != "") & (events["stock_code"] != "")]
        events["_scope_rank"] = events["scope"].map(lambda s: _SCOPE_PRIORITY.get(s, 1))
        events = (
            events.sort_values("_scope_rank")
            .drop_duplicates(subset=["branch", "stock_code", "event_date", "event_code"], keep="first")
            .drop(columns=["_scope_rank"])
        )

        def resolve(row: pd.Series) -> Tuple[str, Optional[float], str]:
            if row["exit_return"] is not None and np.isfinite(row["exit_return"]):
                return "completed", float(row["exit_return"]), "實際出清"
            if row["settle_return"] is not None and np.isfinite(row["settle_return"]):
                return "completed", float(row["settle_return"]), row["settle_method"] or "滿期估值"
            return "unresolved", None, ""

        if events.empty:
            raise SheetUnavailableError("A～E 事件表沒有有效事件列")
        resolved = [resolve(row) for _, row in events.iterrows()]
        events["resolution"] = [r[0] for r in resolved]
        events["result_return"] = [r[1] for r in resolved]
        events["result_basis"] = [r[2] for r in resolved]
        # 與回測 calc_result_tag 相同的平手區間；Railway 需設定與回測 workflow 相同的 WINRATE_FLAT_BAND_PCT。
        band = WINRATE_FLAT_BAND_PCT
        events["result"] = events["result_return"].map(
            lambda r: "未完成" if r is None or not np.isfinite(r) else ("勝" if r > band else "敗" if r < -band else "平手")
        )
        events["status"] = np.where(
            events["exit_date"].notna(), "已出清",
            np.where(events["reduce_date"].notna(), "已減碼未出清", "目前持有"),
        )
        events = events.sort_values("event_date").reset_index(drop=True)
        return {
            "events": events,
            "latest_event_date": events["event_date"].max() if not events.empty else None,
            "errors": errors,
        }

    return _cached("abcde_event_rows", TTL_SHEET_SECONDS, build)


def _recent_event_dates(latest: pd.Timestamp, trading_days: int, events: pd.DataFrame) -> Tuple[pd.Timestamp, pd.Timestamp]:
    """以官方交易日曆回推 N 個交易日；日曆取不到時退回事件表實際出現過的日期。"""
    kf = core()
    try:
        dates = [
            pd.Timestamp(d).normalize()
            for d in kf._get_official_trading_dates(latest - pd.Timedelta(days=trading_days * 2 + 20), latest)
        ]
    except Exception as exc:  # 官方休市表失敗時仍可運作
        print(f"⚠️ Discord AI 交易日曆讀取失敗，改用事件表日期：{type(exc).__name__}: {exc}")
        dates = sorted(set(events["event_date"].dropna()))
    dates = [d for d in dates if d <= latest]
    window = dates[-max(1, int(trading_days)):] if dates else [latest]
    return window[0], window[-1]


def _trading_days_between(start: pd.Timestamp, end: pd.Timestamp) -> int:
    """含頭含尾的官方交易日數；日曆失敗時退回工作日數。"""
    try:
        return len(core()._get_official_trading_dates(start, end))
    except Exception as exc:  # 官方休市表失敗時仍回傳近似值
        print(f"⚠️ Discord AI 交易日數改用工作日估算：{type(exc).__name__}: {exc}")
        return len(pd.bdate_range(start, end))


def _event_record(row: pd.Series) -> Dict[str, Any]:
    return {
        "event": row["event_code"],
        "event_date": _fmt_date(row["event_date"]),
        "buy_amount": _num(row["buy_amount"], 0),
        "buy_amount_text": _money_text(row["buy_amount"]),
        "warrant_count": _num(row["warrant_count"], 0),
        "max_single_warrant": row["max_single_warrant"],
        "status": row["status"],
        "resolution": row["resolution"],
        "result": row["result"],
        "result_return_pct": _num(row["result_return"]),
        "exit_amount_text": _money_text(_amount_or_zero(row.get("exit_amount"))) if _amount_or_zero(row.get("exit_amount")) else "",
    }


def detect_current_branch_events(stock_code: str, branch_name: str, lookback_trading_days: int = 5) -> Dict[str, Any]:
    """「這一次」分點在該股票觸發了哪些 A～E 事件（直接讀回測官方輸出，不重判）。"""
    kf = core()
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    code = kf._normalize_stock_name_code_key(stock_code)
    bundle = load_abcde_event_rows()
    events, latest = bundle["events"], bundle["latest_event_date"]
    if latest is None:
        return {"found": False, "branch": canonical, "stock_code": code, "reason": "事件表沒有資料"}
    start, end = _recent_event_dates(latest, lookback_trading_days, events)
    hit = events[
        (events["branch"] == canonical) & (events["stock_code"] == code)
        & (events["event_date"] >= start) & (events["event_date"] <= end)
    ]
    triggered = [c for c in EVENT_CODES if c in set(hit["event_code"])]
    return {
        "found": True,
        "stock_code": code,
        "branch": canonical,
        "window_start": _fmt_date(start),
        "window_end": _fmt_date(end),
        "triggered_events": triggered,
        "events": [_event_record(r) for _, r in hit.iterrows()],
        "event_buy_amount_total": _num(hit["buy_amount"].sum(), 0),
        "overlap_note": "A～E 以單日買進金額分級、區間互斥；同一天只會有一個等級，多個等級代表不同交易日的多筆事件",
        "data_latest_event_date": _fmt_date(latest),
    }


def _outcome_summary(rows: pd.DataFrame) -> Dict[str, Any]:
    """completed／unresolved 分開統計，不把未完成算成功、也不刪除。"""
    completed = rows[rows["resolution"] == "completed"]
    return {
        "cases": int(len(rows)),
        "completed_cases": int(len(completed)),
        "wins": int((completed["result"] == "勝").sum()),
        "losses": int((completed["result"] == "敗").sum()),
        "flats": int((completed["result"] == "平手").sum()),
        "unresolved_cases": int((rows["resolution"] == "unresolved").sum()),
    }


def _outcome_sentence(summary: Dict[str, Any], label: str) -> str:
    if not summary["cases"]:
        return f"{label}沒有案例。"
    text = f"{label}{summary['cases']}筆案例中，{summary['completed_cases']}筆已有結果，其中{summary['wins']}勝{summary['losses']}敗"
    if summary["flats"]:
        text += f"{summary['flats']}平手"
    if summary["unresolved_cases"]:
        text += f"；另{summary['unresolved_cases']}筆仍未完成"
    return text + "。"


def _live_same_stock_flow(stock_code: str, branch: str) -> Dict[str, Any]:
    """用 MoneyDJ 近20交易日分點流水（週報同口徑）整理同分點 × 同股票的逐日操作。"""
    bundle = _warrant_flow_frame(stock_code, 20)
    flow = bundle["flow"]
    dates = list(bundle["window_dates"])
    if flow is None or flow.empty or not dates:
        return {"available": False, "reason": "近20日沒有權證分點流水"}
    sub = flow[flow["branch"] == branch]
    if sub.empty:
        return {"available": True, "has_trades": False, "period_start": _fmt_date(dates[0]), "period_end": _fmt_date(dates[-1])}
    daily = sub.groupby("Date")["net_amount"].sum().reindex(dates, fill_value=0.0)

    def net_last(n: int) -> float:
        return float(daily.tail(n).sum())

    buy_days = [d for d, v in daily.items() if v > 0]
    sell_days = [d for d, v in daily.items() if v < 0]
    signs = [1 if v > 0 else -1 for v in daily.values if v != 0]
    flips = sum(1 for a, b in zip(signs, signs[1:]) if a != b)
    last5 = daily.tail(5)
    by_warrant = sub.groupby(["warrant_code", "warrant_name"])["net_amount"].sum().sort_values(ascending=False)
    rotation_days = []
    for day, g in sub.groupby("Date"):
        per_warrant = g.groupby("warrant_code")["net_amount"].sum()
        if (per_warrant >= 500_000).any() and (per_warrant <= -500_000).any():
            rotation_days.append(_fmt_date(day))
    return {
        "available": True,
        "has_trades": True,
        "period_start": _fmt_date(dates[0]),
        "period_end": _fmt_date(dates[-1]),
        "net_buy_5d": _num(net_last(5), 0),
        "net_buy_10d": _num(net_last(10), 0),
        "net_buy_20d": _num(net_last(20), 0),
        "net_buy_5d_text": _money_text(net_last(5)),
        "net_buy_10d_text": _money_text(net_last(10)),
        "net_buy_20d_text": _money_text(net_last(20)),
        "first_buy_date_20d": _fmt_date(buy_days[0]) if buy_days else "",
        "latest_add_date": _fmt_date(buy_days[-1]) if buy_days else "",
        "latest_sell_date": _fmt_date(sell_days[-1]) if sell_days else "",
        "buy_days_last5": int((last5 > 0).sum()),
        "sell_days_last5": int((last5 < 0).sum()),
        "continuous_buying": bool((last5 > 0).sum() >= 3 and (last5 < 0).sum() == 0),
        "reducing_recently": bool(net_last(5) < 0 or (last5 < 0).sum() >= 2),
        "direction_flips_20d": int(flips),
        "direction_choppy": bool(flips >= 3),
        "warrant_count_20d": int(sub["warrant_code"].nunique()),
        "main_warrants": [
            {"warrant": f"{wc} {wn}".strip(), "net_amount_text": _money_text(v)}
            for (wc, wn), v in by_warrant.head(3).items()
        ],
        "rotation_evidence_days": rotation_days,
        "rotation_note": (
            "同日有一檔權證淨賣≥50萬且另一檔淨買≥50萬，可能是換倉，仍需人工確認"
            if rotation_days else "近20日沒有同日一賣一買的換倉證據（資料不足以判定換倉時不下結論）"
        ),
    }


def get_branch_recent_behavior(
    branch_name: str,
    stock_code: str = "",
    lookback_days: int = 30,
    recent_case_count: int = 10,
    include_live_flow: Optional[bool] = None,
) -> Dict[str, Any]:
    """分點近期操作習性（Recent Behavior Context，不是長期統計證據）。

    A. 同分點 × 同股票：本輪 ABCDE 事件、減碼／出清紀錄，以及 MoneyDJ 近 5／10／20 日淨買超。
    B. 同分點近期所有股票：主要買超與賣超標的、事件分布、頻率、平均布局金額、持有風格、
       最近 N 筆案例的 completed／unresolved。
    """
    kf = core()
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    bundle = load_abcde_event_rows()
    events, latest = bundle["events"], bundle["latest_event_date"]
    if latest is None:
        raise SheetUnavailableError("A～E 事件表沒有資料")
    start, end = _recent_event_dates(latest, lookback_days, events)
    branch_events = events[events["branch"] == canonical]
    window = branch_events[(branch_events["event_date"] >= start) & (branch_events["event_date"] <= end)]

    sells = pd.DataFrame()
    try:
        sell_df = read_sheet_table("每日賣出明細")["df"]
        if not sell_df.empty:
            sells = sell_df[sell_df["分點"].map(kf.normalize_branch_name) == canonical].copy()
            sells["_date"] = sells["日期"].map(_parse_sheet_date)
            sells["_amount"] = sells["賣出金額"].map(_count_value).fillna(0.0)
            sells["_code"] = sells["標的股"].map(kf._normalize_stock_name_code_key)
            sells = sells[(sells["_date"] >= start) & (sells["_date"] <= end)]
    except (ToolDataError, KeyError) as exc:
        print(f"⚠️ Discord AI 每日賣出明細略過：{type(exc).__name__}: {exc}")

    recent_cases = branch_events.sort_values("event_date").tail(max(1, int(recent_case_count)))
    completed_recent = recent_cases[recent_cases["resolution"] == "completed"]
    top_buys = (
        window.groupby("stock_code")["buy_amount"].sum().sort_values(ascending=False).head(5)
        if not window.empty else pd.Series(dtype=float)
    )
    top_sells = (
        sells.groupby("_code")["_amount"].sum().sort_values(ascending=False).head(5)
        if not sells.empty else pd.Series(dtype=float)
    )
    name_map: Dict[str, str] = {}
    try:
        name_map = get_stock_name_map()
    except ToolDataError:
        pass
    holding = completed_recent["holding_days"].dropna()
    avg_holding = float(holding.mean()) if len(holding) else None
    if avg_holding is None:
        style = "近期已完成案例不足，無法判斷持有風格"
    elif avg_holding <= 5:
        style = "近期偏向短線進出"
    elif avg_holding <= 20:
        style = "近期偏向波段"
    else:
        style = "近期偏向長抱"
    recent_summary = _outcome_summary(recent_cases)
    branch_recent = {
        "window_start": _fmt_date(start),
        "window_end": _fmt_date(end),
        "event_count": int(len(window)),
        "active_event_days": int(window["event_date"].nunique()) if not window.empty else 0,
        "event_type_distribution": {c: int((window["event_code"] == c).sum()) for c in EVENT_CODES if (window["event_code"] == c).any()},
        "avg_event_buy_amount_text": _money_text(window["buy_amount"].mean()) if not window.empty else "-",
        "top_buy_stocks": [
            {"stock_code": c, "stock_name": name_map.get(c, ""), "event_buy_amount_text": _money_text(v)}
            for c, v in top_buys.items()
        ],
        "top_sell_stocks": [
            {"stock_code": c, "stock_name": name_map.get(c, ""), "sell_amount_text": _money_text(v)}
            for c, v in top_sells.items()
        ],
        "largest_recent_events": [
            {**_event_record(r), "stock_code": r["stock_code"], "stock_name": name_map.get(r["stock_code"], "")}
            for _, r in window.sort_values("buy_amount", ascending=False).head(3).iterrows()
        ],
        "recent_cases": recent_summary,
        "recent_cases_sentence": _outcome_sentence(recent_summary, "最近"),
        "recent_completed_avg_holding_days": _num(avg_holding, 1),
        "holding_style": style,
    }

    same_stock: Dict[str, Any] = {}
    if stock_code:
        code = kf._normalize_stock_name_code_key(stock_code)
        stock_events = branch_events[branch_events["stock_code"] == code]
        open_events = stock_events[stock_events["status"] != "已出清"]
        round_start = open_events["event_date"].min() if not open_events.empty else None
        stock_sells = sells[sells["_code"] == code] if not sells.empty else pd.DataFrame()
        same_stock = {
            "stock_code": code,
            "stock_name": name_map.get(code, ""),
            "round_first_event_date": _fmt_date(round_start) if round_start is not None else "",
            "round_open_events": [_event_record(r) for _, r in open_events.tail(8).iterrows()],
            "round_event_buy_amount_text": _money_text(open_events["buy_amount"].sum()) if not open_events.empty else "-",
            "round_trading_days_since_start": _trading_days_between(round_start, latest) if round_start is not None else 0,
            "latest_event_date": _fmt_date(stock_events["event_date"].max()) if not stock_events.empty else "",
            "events_in_window": [_event_record(r) for _, r in stock_events[stock_events["event_date"] >= start].iterrows()],
            "sells_in_window": [
                {"date": _fmt_date(r["_date"]), "action": _clean_cell(r.get("狀態", "")), "sell_amount_text": _money_text(r["_amount"]),
                 "return_pct": _clean_cell(r.get("報酬率", ""))}
                for _, r in stock_sells.sort_values("_date").tail(8).iterrows()
            ] if not stock_sells.empty else [],
            "stock_history_cases": _outcome_summary(stock_events),
        }
        if LIVE_FLOW_ENABLE if include_live_flow is None else include_live_flow:
            try:
                same_stock["live_flow"] = _live_same_stock_flow(code, canonical)
            except Exception as exc:  # MoneyDJ 失敗時仍保留 Sheet 事件資料
                same_stock["live_flow"] = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
    return {
        "found": True,
        "branch": canonical,
        "context_note": "近期操作只作為 Recent Behavior Context，不是長期統計證據；未完成案例不計入勝敗",
        "same_stock": same_stock,
        "branch_recent": branch_recent,
        "data_latest_event_date": _fmt_date(latest),
    }



# ============================================================
# Google Sheet 優先：個股追蹤分點籌碼、分點部位、K 線標註
# ============================================================

def _branch_perf_brief(perf: Dict[str, Any], branch: str, codes: List[str]) -> Dict[str, Any]:
    """分點總勝率（背景）＋本次事件別勝率；perf 讀取失敗時回傳空結構。"""
    records = (perf.get("branches") or {}).get(branch) or {}
    overall = records.get("overall") or {}
    events = {}
    for code in codes:
        rec = records.get(code)
        if rec:
            events[code] = {
                "raw_win_rate": rec.get("raw_win_rate"),
                "adjusted_win_rate": rec.get("adjusted_win_rate"),
                "sample_included": _num(rec.get("included_count"), 0),
                "unresolved_count": _num(rec.get("unresolved_count"), 0),
                "weighted_return": rec.get("weighted_return"),
            }
    return {
        "overall_raw_win_rate": overall.get("raw_win_rate"),
        "overall_adjusted_win_rate": overall.get("adjusted_win_rate"),
        "overall_sample_included": _num(overall.get("included_count"), 0),
        "event_performance": events,
    }


def _high_win_rate_branches(perf: Dict[str, Any]) -> List[str]:
    return sorted(
        branch for branch, records in (perf.get("branches") or {}).items()
        if ((records.get("overall") or {}).get("raw_win_rate") or 0) >= HIGH_WIN_RATE_PCT
    )


def selected_five_branches() -> List[str]:
    """週報主程式的精選五分點（WARRANT_SELECTED_BRANCH_FLOW_BRANCHES，預設 華南永昌台中、元大南屯、新光、永豐金內湖、富邦敦南）。"""
    kf = core()
    raw = str(getattr(kf, "SELECTED_BRANCH_FLOW_BRANCHES", "") or "")
    return list(dict.fromkeys(kf.normalize_branch_name(x) for x in re.split(r"[,，、]", raw) if x.strip()))


def display_branch_set() -> Tuple[set, set]:
    """圖片上要顯示的分點（高勝率分點, 精選五分點）；K 線標註與分點動向表共用，兩邊一致。"""
    try:
        high = set(_high_win_rate_branches(read_branch_event_performance()))
    except Exception as exc:  # Sheet 讀不到時不標高勝率分點，K 線照畫
        print(f"⚠️ 高勝率分點清單略過：{type(exc).__name__}: {exc}", flush=True)
        high = set()
    try:
        selected = set(selected_five_branches())
    except Exception:  # 主程式沒有這個設定時只用高勝率分點
        selected = set()
    return high, selected


def sell_detail_coverage() -> Tuple[Optional[pd.Timestamp], Optional[pd.Timestamp], int]:
    """「每日賣出明細」整張表的日期涵蓋範圍。

    這張表可能只保留近期資料，所以比涵蓋範圍更早的出清日「對不到賣出紀錄」是正常的，
    不能當成資料矛盾。分成三種狀態處理：對得上、太舊（表上本來就沒有）、真的缺。
    """
    try:
        df = read_sheet_table("每日賣出明細")["df"]
    except ToolDataError:
        return None, None, 0
    if df is None or df.empty or "日期" not in df.columns:
        return None, None, 0
    dates = df["日期"].map(_parse_sheet_date).dropna()
    if dates.empty:
        return None, None, 0
    return dates.min(), dates.max(), int(len(df))


def _sell_rows(stock_code: str = "", branch: str = "") -> pd.DataFrame:
    """每日賣出明細（減碼／出清）；讀不到時回傳空表，不讓主要回答失敗。"""
    kf = core()
    try:
        df = read_sheet_table("每日賣出明細")["df"]
    except ToolDataError as exc:
        print(f"⚠️ Discord AI 每日賣出明細略過：{exc}")
        return pd.DataFrame()
    if df.empty or not {"分點", "標的股", "日期"}.issubset(df.columns):
        return pd.DataFrame()
    work = df.copy()
    keys = [c for c in ("分點", "標的股", "日期", "權證代號", "狀態", "賣出股數", "賣出金額", "事件日") if c in work.columns]
    if keys:
        work = work.drop_duplicates(subset=keys)
    work["_branch"] = work["分點"].map(kf.normalize_branch_name)
    work["_code"] = work["標的股"].map(kf._normalize_stock_name_code_key)
    if stock_code:
        work = work[work["_code"] == kf._normalize_stock_name_code_key(stock_code)]
    if branch:
        work = work[work["_branch"] == branch]
    work["_date"] = work["日期"].map(_parse_sheet_date)
    amounts = work["賣出金額"] if "賣出金額" in work.columns else pd.Series([""] * len(work), index=work.index)
    work["_amount"] = amounts.map(_count_value).fillna(0.0)
    return work.dropna(subset=["_date"]).sort_values("_date")


CHIPS_DAYS = max(5, _env_int("DISCORD_AI_CHIPS_DAYS", 70))          # 和 K 線圖一樣看近 70 個交易日
# K 線上的賣出標記門檻：低於這個金額的減碼／零星賣出不畫（事件出清不受限制，再小也要標）。
MIN_SELL_MARK_AMOUNT = max(0.0, _env_float("DISCORD_AI_CHART_MIN_SELL_AMOUNT", 200_000.0))


def get_sheet_stock_chips(stock_code: str, days: int = CHIPS_DAYS, lookback_days: int = CHIPS_DAYS) -> Dict[str, Any]:
    """個股的「回測追蹤分點」權證籌碼（全部讀 Google Sheet，不即時抓 MoneyDJ）。

    - 最近 N 個交易日的 A～E 大額買進事件（事件定義＝回測程式）
    - 同一視窗內的減碼／出清（每日賣出明細）與未出清事件（出清需與賣出明細對得上）
    - 每個分點的總勝率（背景）與本次事件別勝率
    """
    code, name = _stock_identity(stock_code)
    days = max(1, int(days or CHIPS_DAYS))
    lookback_days = max(int(lookback_days or CHIPS_DAYS), days)
    bundle = load_abcde_event_rows()
    events, latest = bundle["events"], bundle["latest_event_date"]
    if latest is None:
        raise SheetUnavailableError("A～E 事件表沒有資料")
    start_n, end = _recent_event_dates(latest, days, events)
    start_long, _ = _recent_event_dates(latest, lookback_days, events)
    stock_events = events[events["stock_code"] == code]
    # 隔日衝事件連同它當天的減碼／出清賣出紀錄一起排除，避免分點動向表出現「只有賣出紀錄」的隔日衝分點。
    day_trades = stock_events[_day_trade_mask(stock_events)]
    day_trade_sell_keys = {
        (r["branch"], pd.Timestamp(d).normalize())
        for _, r in day_trades.iterrows() for d in (r.get("exit_date"), r.get("reduce_date"))
        if d is not None and not pd.isna(d)
    }
    stock_events = stock_events.drop(day_trades.index)
    try:
        perf = read_branch_event_performance()
    except ToolDataError as exc:
        print(f"⚠️ Discord AI 勝率統計略過：{exc}")
        perf = {}
    high_set = set(_high_win_rate_branches(perf))
    sells = _sell_rows(code)
    if day_trade_sell_keys and not sells.empty:
        keys = list(zip(sells["_branch"], pd.to_datetime(sells["_date"]).dt.normalize()))
        sells = sells[[key not in day_trade_sell_keys for key in keys]]
    sells_long = sells[sells["_date"] >= start_long] if not sells.empty else sells
    # 出清核對用的原始賣出（不套金額門檻），與 K 線標註同一套規則，避免圖文不一致。
    chips_cover_start, _, _ = sell_detail_coverage()
    verified_sell_keys = set()
    if not sells_long.empty:
        for _, srow in sells_long.iterrows():
            if float(srow.get("_amount") or 0.0) > 0:
                verified_sell_keys.add((str(srow["_branch"]), pd.Timestamp(srow["_date"]).normalize()))
    # 顯示用的賣出門檻與 K 線標註一致（低於門檻的零星賣出不列）。
    if not sells_long.empty:
        sells_long = sells_long[sells_long["_amount"] >= MIN_SELL_MARK_AMOUNT]

    branches = set(stock_events.loc[stock_events["event_date"] >= start_long, "branch"])
    if not sells_long.empty:
        branches |= set(sells_long["_branch"])
    rows: List[Dict[str, Any]] = []
    for branch in sorted(branches):
        b_events = stock_events[stock_events["branch"] == branch]
        recent = b_events[b_events["event_date"] >= start_n]
        long_events = b_events[b_events["event_date"] >= start_long]
        open_events = b_events[b_events["status"] != "已出清"]
        b_sells = sells_long[sells_long["_branch"] == branch] if not sells_long.empty else sells_long
        codes = [c for c in EVENT_CODES if c in set(recent["event_code"])] or [
            c for c in EVENT_CODES if c in set(long_events["event_code"])
        ]
        brief = _branch_perf_brief(perf, branch, codes)
        # 視窗內的事件才算數，而且「出清」要和每日賣出明細對得上（與 K 線標註同一套規則）。
        window_events = long_events
        exited = 0
        for _, erow in window_events.iterrows():
            exit_date = erow.get("exit_date")
            if exit_date is None or pd.isna(exit_date):
                continue
            moment = pd.Timestamp(exit_date).normalize()
            own_exit = _amount_or_zero(erow.get("exit_amount"))
            # 事件表自己有出清金額最優先；其次比對每日賣出明細；再不然就是那段期間表上沒資料。
            if own_exit > 0 or (branch, moment) in verified_sell_keys or (
                    chips_cover_start is not None and moment < chips_cover_start):
                exited += 1
        total_events = int(len(window_events))
        holding = max(0, total_events - exited)
        buy_sum = float(window_events["buy_amount"].sum()) if total_events else 0.0
        sell_sum = float(b_sells["_amount"].sum()) if not b_sells.empty else 0.0
        remain_pct = None
        if buy_sum > 0:
            remain_pct = max(0.0, min(100.0, (1.0 - sell_sum / buy_sum) * 100.0))
        if total_events == 0:
            position = "只有賣出紀錄，沒有 A～E 買進事件"
        elif holding <= 0:
            position = f"{total_events} 筆 A～E 事件已全部出清"
        else:
            position = f"持有中 {holding}/{total_events} 筆"
            if remain_pct is not None and sell_sum > 0:
                position += f"・估剩約 {remain_pct:.0f}%（僅供參考）"
        rows.append({
            "branch": branch,
            "is_high_win_rate": branch in high_set,
            "events_recent": [_event_record(r) for _, r in recent.iterrows()],
            "event_buy_amount_recent_text": _money_text(recent["buy_amount"].sum()) if not recent.empty else "-",
            "event_buy_amount_lookback_text": _money_text(long_events["buy_amount"].sum()) if not long_events.empty else "-",
            "_sort_recent": float(recent["buy_amount"].sum()) if not recent.empty else 0.0,
            "_sort_long": float(long_events["buy_amount"].sum()) if not long_events.empty else 0.0,
            "open_event_count": int(holding),
            "event_count_lookback": int(total_events),
            "exited_count_lookback": int(exited),
            "remaining_pct_estimate": _num(remain_pct) if remain_pct is not None else None,
            "position_status": position,
            "reduce_or_exit_lookback": [
                {"date": _fmt_date(r["_date"]), "action": _clean_cell(r.get("狀態", "")), "sell_amount_text": _money_text(r["_amount"])}
                for _, r in b_sells.tail(5).iterrows()
            ] if not b_sells.empty else [],
            "overall_win_rate_background": brief.get("overall_raw_win_rate"),
            "overall_sample_included": brief.get("overall_sample_included"),
            "event_performance": brief.get("event_performance"),
        })
    # 只留「近期有 A～E 事件」或「區間內有事件／有效賣出」的分點；高勝率與近期金額優先。
    rows = [r for r in rows if r["_sort_recent"] > 0 or r["_sort_long"] > 0 or r["reduce_or_exit_lookback"]]
    # 10-12：仍持有中的分點排在已全部出清之前（避免 AI 標題寫一兩個月前已出清的分點）
    rows.sort(key=lambda r: (r["_sort_recent"] > 0, r["open_event_count"] > 0, r["is_high_win_rate"], r["_sort_recent"], r["_sort_long"]), reverse=True)
    for row in rows:
        row.pop("_sort_recent", None)
        row.pop("_sort_long", None)
    return {
        "stock_code": code,
        "stock_name": name,
        "available": bool(rows),
        "reason": "" if rows else f"近 {lookback_days} 個交易日，回測追蹤分點在這檔股票沒有 A～E 事件或賣出紀錄",
        "period_recent": f"{_fmt_date(start_n)}～{_fmt_date(end)}（{days} 個交易日）",
        "period_lookback": f"{_fmt_date(start_long)}～{_fmt_date(end)}（{lookback_days} 個交易日）",
        "data_latest_event_date": _fmt_date(latest),
        "high_win_rate_threshold_pct": HIGH_WIN_RATE_PCT,
        "branches": rows[:8],
        "data_source": "回測追蹤分點的 A～E 事件（單日權證買進≥100萬）、每日賣出明細、勝率統計",
        "definition_note": "只涵蓋回測追蹤的分點；未達 A～E 門檻的小額買進不在事件表內；勝率為歷史統計，不代表未來結果",
    }


TOP_WARRANT_LIMIT = _env_int("DISCORD_AI_TOP_WARRANT_LIMIT", 5)
TOP15_SHEET = "快取_TOP15共識淨買超"
TOP15_SCOPE = os.getenv("DISCORD_AI_TOP15_SCOPE", "全分點").strip() or "全分點"


def _sheet_number(value: Any) -> Optional[float]:
    text = _clean_cell(value).replace(",", "").replace("%", "").replace("*", "").strip()
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def top15_title(trading_days: Optional[float]) -> str:
    """給使用者看的排行名稱：不用「共識／全分點」等內部術語，改用統計期間描述。"""
    prefix = "權證淨買超排行" if TOP15_SCOPE == "全分點" else "精選分點權證淨買超排行"
    return f"{prefix}（近 {int(trading_days)} 個交易日）" if trading_days else prefix


def _top15_return_text(row: Any) -> str:
    """報酬率欄位有時是「-15.65%*」文字、有時是 -0.0404 這種比例，統一成百分比文字（*＝含備援估價）。"""
    text = _clean_cell(row.get("報酬率文字", ""))
    if "%" in text:
        return text
    number = _sheet_number(row.get("報酬率文字")) if text else None
    if number is None:
        number = _sheet_number(row.get("報酬率"))
    if number is None:
        return ""
    if abs(number) <= 1:  # 比例（-0.0404）轉成百分比
        number *= 100
    return f"{number:+.2f}%"


def get_top_warrant_buy_stocks(limit: int = TOP_WARRANT_LIMIT) -> Dict[str, Any]:
    """權證共識淨買超排行：直接讀使用者統計好的「快取_TOP15共識淨買超」，取統計日期最新的一批（預設資料範圍＝全分點）。"""
    kf = core()
    limit = max(1, min(int(limit or TOP_WARRANT_LIMIT), 15))
    df = read_sheet_table(TOP15_SHEET)["df"].copy()
    required = {"資料範圍", "統計日期", "排名", "標的股"}
    if df.empty or not required.issubset(df.columns):
        raise SheetUnavailableError(f"{TOP15_SHEET} 沒有資料或欄位不足")
    df["_date"] = df["統計日期"].map(_parse_sheet_date)
    df["_rank"] = df["排名"].map(_sheet_number)
    scoped = df[(df["資料範圍"].map(_clean_cell) == TOP15_SCOPE) & df["_date"].notna() & df["_rank"].notna()]
    if scoped.empty:
        raise SheetUnavailableError(f"{TOP15_SHEET} 沒有「{TOP15_SCOPE}」的資料")
    latest_date = scoped["_date"].max()
    latest = scoped[scoped["_date"] == latest_date]
    if "更新時間" in latest.columns and "run_id" in latest.columns:
        # 同一統計日期若重跑多次，只取最後一次 run 的結果。
        last_run = latest.sort_values("更新時間")["run_id"].iloc[-1]
        latest = latest[latest["run_id"] == last_run]
    latest = latest.sort_values("_rank").drop_duplicates(subset=["標的股"], keep="first").head(limit)
    high, selected = display_branch_set()
    rows = []
    for _, r in latest.iterrows():
        branches = []
        for line in [x.strip() for x in _clean_cell(r.get("參與分點明細", "")).split("\n") if x.strip()][:3]:
            name = line.split(" ", 1)[0]
            normalized = kf.normalize_branch_name(name)
            branches.append({"detail": line, "is_high_win_rate": normalized in high, "is_selected_five": normalized in selected})
        net = _sheet_number(r.get("淨買超成本"))
        rows.append({
            "rank": int(r["_rank"]),
            "stock_code": kf._normalize_stock_name_code_key(_clean_cell(r["標的股"])),
            "stock_name": _clean_cell(r.get("標的名稱", "")),
            "net_buy_cost_text": _money_text(net) if net is not None else _clean_cell(r.get("淨買超成本", "")),
            "branch_count": _sheet_number(r.get("參與分點數")),
            "top_branches": branches,
            "events": _clean_cell(r.get("事件", "")),
            "warrant_count": _sheet_number(r.get("權證檔數")),
            "unrealized_return_text": _top15_return_text(r),
            "sheet_pattern": _clean_cell(r.get("型態", "")),
        })
    first = latest.iloc[0] if not latest.empty else {}
    return {
        "available": bool(rows),
        "reason": "" if rows else f"{TOP15_SHEET} 最新一批沒有資料",
        "source": top15_title(_sheet_number(first.get("有效交易日數")) if len(rows) else None),
        "stat_date": _fmt_date(latest_date),
        "period": _clean_cell(first.get("統計期間", "")) if len(rows) else "",
        "valid_trading_days": _sheet_number(first.get("有效交易日數")) if len(rows) else None,
        "stocks": rows,
        "definition_note": "追蹤分點在統計期間內的權證共識淨買超（淨買超成本＝買進成本扣除賣出），報酬率為這些部位目前的估計未實現損益；不是全市場權證買超",
    }


def get_branch_stock_position(branch_name: str, stock_code: str) -> Dict[str, Any]:
    """分點在某股票的部位是否還在：依回測 FIFO 的 A～E 事件狀態與每日賣出明細判斷（只讀 Sheet）。"""
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    code, name = _stock_identity(stock_code)
    bundle = load_abcde_event_rows()
    events, latest = bundle["events"], bundle["latest_event_date"]
    if latest is None:
        raise SheetUnavailableError("A～E 事件表沒有資料")
    rows = events[(events["branch"] == canonical) & (events["stock_code"] == code)].sort_values("event_date")
    open_rows = rows[rows["status"] != "已出清"]
    closed_rows = rows[rows["status"] == "已出清"]
    sells = _sell_rows(code, canonical)
    if not open_rows.empty:
        reduced = int((open_rows["status"] == "已減碼未出清").sum())
        status = (
            f"部位仍在：{len(open_rows)} 筆 A～E 事件尚未出清（最早 {_fmt_date(open_rows['event_date'].min())}"
            + (f"，其中 {reduced} 筆已減碼" if reduced else "") + "）"
        )
    elif not rows.empty:
        last_exit = closed_rows["exit_date"].dropna().max() if not closed_rows.empty else None
        status = f"A～E 事件部位已全部出清（最後出清 {_fmt_date(last_exit)}）"
    else:
        status = "回測事件表沒有這個分點在這檔股票的 A～E 事件"
    try:
        perf = read_branch_event_performance()
    except ToolDataError:
        perf = {}
    return {
        "found": True,
        "branch": canonical,
        "stock_code": code,
        "stock_name": name,
        "position_status": status,
        "open_events": [_event_record(r) for _, r in open_rows.tail(10).iterrows()],
        "recent_closed_events": [
            {**_event_record(r), "exit_date": _fmt_date(r["exit_date"])} for _, r in closed_rows.tail(5).iterrows()
        ],
        "recent_sells": [
            {"date": _fmt_date(r["_date"]), "action": _clean_cell(r.get("狀態", "")), "event": _clean_cell(r.get("事件", "")),
             "warrant": _clean_cell(r.get("權證名稱", "")), "sell_amount_text": _money_text(r["_amount"])}
            for _, r in sells.tail(8).iterrows()
        ] if not sells.empty else [],
        "branch_performance": _branch_perf_brief(perf, canonical, [c for c in EVENT_CODES if c in set(rows["event_code"])]),
        "data_latest_event_date": _fmt_date(latest),
        "data_source": "A～E 事件（回測 FIFO 狀態）與每日賣出明細",
        "definition_note": "部位依回測 FIFO 追蹤「達 A～E 門檻的事件」；未達門檻的小額買進不在內，因此不是券商實際庫存",
    }


def _day_trade_mask(rows: pd.DataFrame) -> pd.Series:
    """隔日衝事件：已出清，且出清日距買進日 ≤ DAYTRADE_MAX_HOLD_DAYS 個交易日（以平日計，1＝隔一個交易日就出清）。"""
    if rows.empty or DAYTRADE_MAX_HOLD_DAYS <= 0:
        return pd.Series(False, index=rows.index)

    def is_day_trade(row: pd.Series) -> bool:
        buy, exit_ = row.get("event_date"), row.get("exit_date")
        if row.get("status") != "已出清" or buy is None or exit_ is None or pd.isna(buy) or pd.isna(exit_):
            return False
        held = int(np.busday_count(pd.Timestamp(buy).date(), pd.Timestamp(exit_).date()))
        return 0 <= held <= DAYTRADE_MAX_HOLD_DAYS

    return rows.apply(is_day_trade, axis=1).astype(bool)


BRANCH_WINDOW_MAX_DAYS = max(10, _env_int("DISCORD_AI_BRANCH_WINDOW_MAX_DAYS", 250))


def _plain_money(value: Any) -> str:
    """不帶正負號的金額文字（主程式 fmt_money 會自帶 +／-，圖卡自己加號才不會變成「++」「-+」）。"""
    text = str(_money_text(abs(float(value or 0.0)))).lstrip("+-")
    return text if any(unit in text for unit in ("萬", "億", "元")) else f"{text}元"   # 不到 1 萬時主程式不帶單位


def _event_codes_text(codes: List[str]) -> str:
    """["B", "A", "B"] → "A、B×2"（依 A～E 排序）。"""
    counts: Dict[str, int] = {}
    for code in codes:
        counts[code] = counts.get(code, 0) + 1
    return "、".join(f"{c}×{n}" if n > 1 else c for c, n in sorted(counts.items()))


def _event_window_from_events(branch_name: str, days: int = CHIPS_DAYS) -> Dict[str, Any]:
    """指定分點近 N 個交易日的權證布局（只讀 Sheet）：
    - 買進＝視窗內的 A～E 事件（單日權證買進 100 萬以上；小額買進不在事件表）
    - 減碼／出清＝事件表同一列的減碼／出清日期與金額（視窗內發生的，含視窗前買進的事件）
    - 隔日衝事件排除（和個股權證籌碼同一套規則）"""
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    requested = max(1, int(days or CHIPS_DAYS))
    days = min(requested, BRANCH_WINDOW_MAX_DAYS)
    bundle = load_abcde_event_rows()
    events, latest = bundle["events"], bundle["latest_event_date"]
    if latest is None:
        raise SheetUnavailableError("A～E 事件表沒有資料")
    start, end = _recent_event_dates(latest, days, events)
    earliest = events["event_date"].min()
    mine = events[events["branch"] == canonical]
    mine = mine.drop(mine[_day_trade_mask(mine)].index)
    try:
        names = get_stock_name_map()
    except Exception:
        names = {}

    def inside(value: Any) -> bool:
        return value is not None and not pd.isna(value) and start <= pd.Timestamp(value).normalize() <= end

    bought = mine[(mine["event_date"] >= start) & (mine["event_date"] <= end)]
    stocks: Dict[str, Dict[str, Any]] = {}

    def entry(code: str) -> Dict[str, Any]:
        return stocks.setdefault(code, {"stock_code": code, "stock_name": names.get(code, ""), "codes": [], "dates": [],
                                        "buy": 0.0, "sell": 0.0, "events": 0, "holding": 0, "exited_any": False,
                                        "reduced_any": False})

    for _, row in bought.iterrows():
        item = entry(row["stock_code"])
        item["codes"].append(row["event_code"])
        item["dates"].append(pd.Timestamp(row["event_date"]))
        item["buy"] += float(row["buy_amount"] or 0.0)
        item["events"] += 1
        item["holding"] += int(row["status"] != "已出清")
    for _, row in mine.iterrows():
        if inside(row.get("reduce_date")):
            item = entry(row["stock_code"])
            item["sell"] += _amount_or_zero(row.get("reduce_amount"))
            item["reduced_any"] = True
        if inside(row.get("exit_date")):
            item = entry(row["stock_code"])
            item["sell"] += _amount_or_zero(row.get("exit_amount"))
            item["exited_any"] = True

    def label(item: Dict[str, Any]) -> str:
        return f"{item['stock_name']}（{item['stock_code']}）" if item["stock_name"] else item["stock_code"]

    def state(item: Dict[str, Any]) -> str:
        if item["events"]:
            return "已出清" if item["holding"] == 0 else f"持有 {item['holding']}/{item['events']}"
        return "出清" if item["exited_any"] else "減碼"

    rows = []
    for item in stocks.values():
        rows.append({
            "stock_code": item["stock_code"], "stock_name": item["stock_name"], "label": label(item),
            "event_codes": _event_codes_text(item["codes"]), "event_count": item["events"],
            "first_event_date": _fmt_date(min(item["dates"])) if item["dates"] else "",
            "last_event_date": _fmt_date(max(item["dates"])) if item["dates"] else "",
            "buy_amount": _num(item["buy"], 0), "buy_amount_text": _plain_money(item["buy"]) if item["buy"] else "-",
            "sell_amount": _num(item["sell"], 0), "sell_amount_text": _plain_money(item["sell"]) if item["sell"] else "-",
            "holding_count": item["holding"], "state": state(item),
            "sell_action": "出清" if item["exited_any"] else "減碼" if item["reduced_any"] else "",
        })
    buys = sorted([r for r in rows if r["event_count"]], key=lambda r: (-r["buy_amount"], r["stock_code"]))
    sells = sorted([r for r in rows if r["sell_action"]], key=lambda r: (-r["sell_amount"], r["stock_code"]))
    recent = bought.sort_values("event_date", ascending=False).head(8)
    total_buy = float(bought["buy_amount"].sum()) if not bought.empty else 0.0
    total_sell = sum(r["sell_amount"] or 0.0 for r in rows)
    note = ""
    if earliest is not None and not pd.isna(earliest) and pd.Timestamp(start) < pd.Timestamp(earliest):
        note = f"事件表最早只到 {_fmt_date(earliest)}，更早的事件不在表內"
    return {
        "found": True, "source": "events", "branch": canonical, "requested_days": requested, "trading_days": days,
        "period_start": _fmt_date(start), "period_end": _fmt_date(end),
        "period": f"{_fmt_date(start)}～{_fmt_date(end)}（{days} 個交易日）",
        "data_latest_event_date": _fmt_date(latest), "coverage_note": note,
        "event_count": int(len(bought)), "buy_amount_text": _plain_money(total_buy) if total_buy else "0",
        "sell_amount_text": _plain_money(total_sell) if total_sell else "0",
        "holding_count": int(sum(r["holding_count"] for r in rows)),
        "buy_stocks": buys[:8], "sell_stocks": sells[:8],
        "stocks": (buys + [r for r in sells if not r["event_count"]])[:10],
        "recent_events": [{"stock_label": names.get(r["stock_code"], r["stock_code"]), "event": r["event_code"],
                           "event_date": _fmt_date(r["event_date"])} for _, r in recent.iterrows()],
        "available": bool(rows),
        "reason": "" if rows else f"近 {days} 個交易日，{canonical} 沒有 A～E 權證事件或減碼出清紀錄",
        "data_source": "回測 A～E 事件表（含每筆事件的減碼／出清金額）",
        "definition_note": "只含回測追蹤的 A～E 事件（單日權證買進 100 萬以上），小額買進不在事件表內；隔日衝事件已排除",
    }


_WARRANT_ITEM_RE = re.compile(r"^\s*([0-9A-Za-z]{4,8})\s+(.+?)\s*$")


def _warrant_items(row: pd.Series) -> List[Tuple[str, str]]:
    """事件的「權證清單」（055918 元金2X元富58購05；045034 東元元富55購01）→ [(代號, 名稱)]；清單空白時用最大單筆權證。"""
    text = _clean_cell(row.get("warrant_list", "")) or _clean_cell(row.get("max_single_warrant", ""))
    items = []
    for part in re.split(r"[；;\n]+", text):
        part = part.strip()
        if not part:
            continue
        match = _WARRANT_ITEM_RE.match(part)
        items.append((match.group(1), match.group(2)) if match else (part, ""))
    return items


def _event_state(row: pd.Series) -> str:
    if row.get("status") == "已出清" and row.get("exit_date") is not None and not pd.isna(row.get("exit_date")):
        return f"出清 {_fmt_date(row['exit_date'])[5:]}"
    if row.get("status") == "已減碼未出清" and row.get("reduce_date") is not None and not pd.isna(row.get("reduce_date")):
        return f"減碼 {_fmt_date(row['reduce_date'])[5:]}"
    return "持有"


def _warrant_detail_from_events(branch_name: str, days: int = CHIPS_DAYS, stock_code: str = "") -> Dict[str, Any]:
    """指定分點近 N 個交易日買了哪些權證（代號＋名稱），依標的分組（只讀 A～E 事件表的權證清單）。
    權證清單沒有逐檔金額；只有「最大單筆權證」有金額，其餘顯示「-」。"""
    summary = _event_window_from_events(branch_name, days)
    if not summary.get("found"):
        return summary
    canonical = summary["branch"]
    start, end = pd.Timestamp(summary["period_start"]), pd.Timestamp(summary["period_end"])
    events = load_abcde_event_rows()["events"]
    mine = events[events["branch"] == canonical]
    mine = mine.drop(mine[_day_trade_mask(mine)].index)
    bought = mine[(mine["event_date"] >= start) & (mine["event_date"] <= end)].sort_values("event_date")
    code = core()._normalize_stock_name_code_key(stock_code) if stock_code else ""
    if code:
        bought = bought[bought["stock_code"] == code]
    warrants: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for _, row in bought.iterrows():
        max_code = _clean_cell(row.get("max_single_warrant", "")).split(" ")[0]
        for wcode, wname in _warrant_items(row):
            item = warrants.setdefault((row["stock_code"], wcode), {
                "warrant_code": wcode, "warrant_name": wname, "codes": [], "dates": [], "max_amount": 0.0, "state": "持有"})
            item["warrant_name"] = item["warrant_name"] or wname
            item["codes"].append(row["event_code"])
            item["dates"].append(pd.Timestamp(row["event_date"]))
            item["state"] = _event_state(row)                     # 依事件日排序，最後一筆事件的狀態為準
            if wcode == max_code:
                item["max_amount"] = max(item["max_amount"], float(row.get("max_single_amount") or 0.0))
    by_stock: Dict[str, List[Dict[str, Any]]] = {}
    for (stock, _), item in warrants.items():
        by_stock.setdefault(stock, []).append({
            "warrant_code": item["warrant_code"], "warrant_name": item["warrant_name"],
            "event_codes": _event_codes_text(item["codes"]),
            "first_date": _fmt_date(min(item["dates"])), "last_date": _fmt_date(max(item["dates"])),
            "max_amount_text": _plain_money(item["max_amount"]) if item["max_amount"] else "-", "state": item["state"],
            "_last": max(item["dates"]), "_amount": item["max_amount"]})
    stock_rows = {r["stock_code"]: r for r in summary.get("stocks") or []}
    for r in summary.get("buy_stocks") or []:
        stock_rows.setdefault(r["stock_code"], r)
    order = [r["stock_code"] for r in summary.get("buy_stocks") or []] + sorted(set(by_stock) - {r["stock_code"] for r in summary.get("buy_stocks") or []})
    group_limit, warrant_limit = (1, 20) if code else (4, 6)
    groups, hidden_stocks, hidden_warrants = [], [], 0
    for stock in [s for s in order if s in by_stock]:
        rows = sorted(by_stock[stock], key=lambda r: (r["_last"], r["_amount"]), reverse=True)
        if len(groups) >= group_limit:
            hidden_stocks.append(stock_rows.get(stock, {}).get("label") or stock)
            continue
        hidden_warrants += max(0, len(rows) - warrant_limit)
        info = stock_rows.get(stock, {})
        groups.append({"stock_code": stock, "label": info.get("label") or stock,
                       "event_codes": info.get("event_codes", ""), "buy_amount_text": info.get("buy_amount_text", "-"),
                       "state": info.get("state", ""), "warrant_count": len(rows),
                       "warrants": [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows[:warrant_limit]]})
    return {
        "found": True, "source": "events", "branch": canonical, "stock_code": code, "requested_days": summary["requested_days"],
        "trading_days": summary["trading_days"], "period_start": summary["period_start"], "period_end": summary["period_end"],
        "coverage_note": summary.get("coverage_note", ""), "warrant_count": len(warrants), "groups": groups,
        "hidden_stocks": hidden_stocks, "hidden_warrants": hidden_warrants, "available": bool(groups),
        "reason": "" if groups else (f"近 {summary['trading_days']} 個交易日，{canonical}"
                                     + (f" 在 {code}" if code else "") + " 沒有 A～E 權證事件"),
        "data_source": "回測 A～E 事件表的權證清單與最大單筆權證",
        "definition_note": "權證代號與名稱取自 A～E 事件（單日權證買進 100 萬以上）的權證清單；清單沒有逐檔金額，只有最大單筆權證有金額；狀態依該權證最後一筆事件",
    }


# ============================================================
# 分點權證部位（release data-store 逐日買賣＋Sheet 補最近幾天）：FIFO 算剩餘張數與剩餘成本
# ============================================================

def _lots_text(shares: float) -> str:
    return f"{shares / 1000:,.0f}張"


def _branch_positions(canonical: str) -> Optional[Dict[str, Any]]:
    """分點每檔權證的 FIFO 部位。歷史來自 release（warrant_store）；release 之後的日子用 Sheet 補：
    賣出＝每日賣出明細（逐檔、有張數）；買進＝A～E 事件（100 萬以上；單一權證的事件直接記到該檔，
    多檔權證的事件張數無法拆分，記成該標的的「未拆分」部位）。release 還沒同步時回 None（呼叫端退回事件表算法）。"""
    import warrant_store
    try:
        if not warrant_store.available():
            return None
        history = warrant_store.branch_history(canonical)
        store_max = warrant_store.latest_date()
    except local_market_cache.DBError as exc:
        print(f"⚠️ 權證分點歷史庫讀取失敗，改用事件表：{exc}", flush=True)
        return None
    kf = core()
    records = [dict(r, source="store") for r in history]
    cutoff = pd.Timestamp(store_max) if store_max else None
    sells = _sell_rows(branch=canonical)
    if cutoff is not None and not sells.empty:
        for _, row in sells[sells["_date"] > cutoff].iterrows():
            code = _clean_cell(row.get("權證代號", ""))
            if not code:
                continue
            shares = _count_value(row.get("賣出股數", "")) or (_count_value(row.get("賣出張數", "")) or 0.0) * 1000
            records.append({"warrant": code, "stock": row["_code"], "date": _fmt_date(row["_date"]).replace("/", "-"),
                            "buy_sh": 0, "sell_sh": int(shares or 0), "buy_amt": 0, "sell_amt": int(row["_amount"] or 0),
                            "source": "sheet"})
    pseudo: Dict[str, Dict[str, str]] = {}
    try:
        events = load_abcde_event_rows()["events"]
    except ToolDataError:
        events = pd.DataFrame()
    # Sheet A～E 事件的權證清單：權證代號 → 標的（新掛牌權證名稱表還沒有時的最後備援，新事件優先）
    event_stock: Dict[str, str] = {}
    if not events.empty:
        for _, row in events[events["branch"] == canonical].sort_values("event_date").iterrows():
            for wcode, _ in _warrant_items(row):
                event_stock[wcode] = row["stock_code"]
    if cutoff is not None and not events.empty:
        gap = events[(events["branch"] == canonical) & (events["event_date"] > cutoff)]
        for _, row in gap.iterrows():
            items = _warrant_items(row)
            day = _fmt_date(row["event_date"]).replace("/", "-")
            shares = int(float(row.get("lots") or 0) * 1000)
            if len(items) == 1:
                code = items[0][0]
            else:
                code = f"~{row['stock_code']}~{day}~{row['event_code']}"
                pseudo[code] = {"name": f"（{row['event_code']} 事件 {len(items)} 檔權證，張數未拆分）", "stock": row["stock_code"]}
            records.append({"warrant": code, "stock": row["stock_code"], "date": day, "buy_sh": shares, "sell_sh": 0,
                            "buy_amt": int(float(row.get("buy_amount") or 0)), "sell_amt": 0, "source": "sheet_event"})
    # 同一天先算買進、再扣賣出（和歷史庫「一天一筆」的算法相同）；Sheet 的賣出明細排在事件前面，
    # 不排的話沒庫存時賣出會扣不到，剩餘張數就算太多
    records.sort(key=lambda r: (r["date"], r["warrant"], not r["buy_sh"]))
    # 標的：歷史庫有些列的標的股是空的 → 先用權證名稱表，再用權證基本資料的標的名稱反查代號
    real_codes = [r["warrant"] for r in records if not r["warrant"].startswith("~")]
    warrant_names = warrant_store.names(real_codes)
    metas = warrant_store.meta(real_codes)
    stock_name_map, stock_code_by_name = warrant_store.stock_names()

    def stock_of(rec: Dict[str, Any]) -> str:
        stock = kf._normalize_stock_name_code_key(rec["stock"]) if rec["stock"] else ""
        if stock:
            return stock
        info = warrant_names.get(rec["warrant"]) or {}
        return (info.get("stock") or stock_code_by_name.get((metas.get(rec["warrant"]) or {}).get("stock_name", ""), "")
                or stock_code_by_name.get(info.get("stock_name", ""), "") or event_stock.get(rec["warrant"], ""))

    # 權證代號會回收重用：部位以「權證代號＋標的」為單位，避免新舊兩檔權證的張數混在一起
    positions: Dict[str, Dict[str, Any]] = {}
    for rec in records:
        stock = stock_of(rec)
        key = f"{rec['warrant']}|{stock}"
        p = positions.setdefault(key, {"warrant": rec["warrant"], "stock": stock,
                                       "lots": deque(), "remaining": 0.0, "cycle_bought": 0.0, "days": []})
        if rec["buy_sh"] > 0:
            if p["remaining"] <= 0:
                p["cycle_bought"] = 0.0          # 新的一輪持有：剩餘比例以這一輪買進的張數為分母
            p["lots"].append([float(rec["buy_sh"]), float(rec["buy_amt"])])
            p["remaining"] += rec["buy_sh"]
            p["cycle_bought"] += rec["buy_sh"]
        need = float(min(rec["sell_sh"], p["remaining"])) if rec["sell_sh"] > 0 else 0.0   # 賣超過庫存（資料不一致）時只扣到 0
        while need > 1e-9 and p["lots"]:
            lot = p["lots"][0]
            take = min(need, lot[0])
            lot[1] -= lot[1] * take / lot[0]
            lot[0] -= take
            need -= take
            p["remaining"] -= take
            if lot[0] <= 1e-9:
                p["lots"].popleft()
        p["days"].append((rec["date"], rec["buy_sh"], rec["sell_sh"], rec["buy_amt"], rec["sell_amt"]))
    today = taipei_now().strftime("%Y-%m-%d")
    snapshot = warrant_store.meta_snapshot_date()
    for p in positions.values():
        code = p["warrant"]
        info = warrant_names.get(code) or pseudo.get(code) or {}
        meta_info = metas.get(code) or {}
        # 名稱表是這個代號「最後一次」的權證；標的對不上時代表代號已被重用，改用基本資料或留空
        same = not info.get("stock") or info.get("stock") == p["stock"]
        p["stock_name"] = stock_name_map.get(p["stock"], "") or (info.get("stock_name", "") if same else "")
        # 10-25：權證名稱以「目前掛牌的基本資料」為準（例：089177 歷史庫名稱是舊的「元債2X元富4A購02」，
        # 現在其實是「永擎元大63購03」）；基本資料標的對不上或沒有這檔，才用歷史庫名稱
        # 名稱不含標的股名＝很可能是代號回收前的舊名稱：寧可只顯示代號，也不顯示錯的名稱
        p["name"] = warrant_display_name(p["stock"], p["stock_name"], meta_info, info if same else {})             or ("" if p["stock_name"] else (info.get("name", "") if same else ""))
        p["meta"] = meta_info if (not meta_info.get("stock_name") or meta_info.get("stock_name") == p["stock_name"]) else {}
        p["remaining_cost"] = sum(lot[1] for lot in p["lots"])
        last_trade = p["meta"].get("last_trade") or ""
        last_activity = max((d[0] for d in p["days"]), default="")
        # 基本資料快照裡沒有這檔、而且快照日前就有交易＝已下市／到期（快照後才掛牌的新權證不受影響）
        delisted = (not code.startswith("~") and code not in metas and bool(snapshot) and last_activity < snapshot)
        p["expired"] = bool(p["remaining"] > 0 and ((last_trade and last_trade < today) or delisted))
    dates = [r["date"] for r in records]
    return {"positions": positions, "store_max": store_max, "latest": max(dates) if dates else store_max,
            "gap_dates": sorted({r["date"] for r in records if r["source"] != "store"})}


def _window_sums(p: Dict[str, Any], start: str, end: str) -> Tuple[float, float, float, float, str]:
    """視窗內買進股數、賣出股數、買進金額、賣出金額、最近買進日。"""
    buy_sh = sell_sh = buy_amt = sell_amt = 0.0
    last = ""
    for day, b_sh, s_sh, b_amt, s_amt in p["days"]:
        if start <= day <= end:
            buy_sh, sell_sh, buy_amt, sell_amt = buy_sh + b_sh, sell_sh + s_sh, buy_amt + b_amt, sell_amt + s_amt
            if b_sh > 0:
                last = max(last, day)
    return buy_sh, sell_sh, buy_amt, sell_amt, last


def _store_window(canonical: str, days: int) -> Optional[Dict[str, Any]]:
    """共用：部位＋視窗期間＋視窗內 A～E 事件（隔日衝排除）。"""
    pos = _branch_positions(canonical)
    if pos is None:
        return None
    try:
        events = load_abcde_event_rows()["events"]
    except ToolDataError:
        events = pd.DataFrame(columns=["branch", "event_date", "stock_code", "event_code"])
    latest = pd.Timestamp(pos["latest"] or taipei_now().strftime("%Y-%m-%d"))
    start, end = _recent_event_dates(latest, days, events)
    mine = events[events["branch"] == canonical] if not events.empty else events
    if not mine.empty:
        mine = mine.drop(mine[_day_trade_mask(mine)].index)
        mine = mine[(mine["event_date"] >= start) & (mine["event_date"] <= end)]
    return {"pos": pos, "start": start, "end": end, "s": start.strftime("%Y-%m-%d"), "e": end.strftime("%Y-%m-%d"),
            "events": mine}


def _store_notes(pos: Dict[str, Any]) -> str:
    note = f"張數與金額取自權證分點歷史庫（至 {pos['store_max'].replace('-', '/')}）"
    if pos["gap_dates"]:
        note += (f"，{pos['gap_dates'][0][5:].replace('-', '/')} 之後用 Sheet 補（賣出＝每日賣出明細；"
                 "買進只含 A～E 事件，小額買進要等歷史庫更新）")
    return note


def _event_window_from_store(canonical: str, requested: int, days: int) -> Optional[Dict[str, Any]]:
    ctx = _store_window(canonical, days)
    if ctx is None:
        return None
    pos, s, e, events = ctx["pos"], ctx["s"], ctx["e"], ctx["events"]
    stocks: Dict[str, Dict[str, Any]] = {}
    for p in pos["positions"].values():
        buy_sh, sell_sh, buy_amt, sell_amt, last = _window_sums(p, s, e)
        holding = p["remaining"] > 0 and not p["expired"]
        if not (buy_sh or sell_sh or holding):
            continue
        item = stocks.setdefault(p["stock"], {"stock_code": p["stock"], "stock_name": p["stock_name"], "buy_amt": 0.0,
                                              "sell_amt": 0.0, "remaining": 0.0, "cycle": 0.0, "cost": 0.0, "last": "",
                                              "warrants": 0, "expired": 0})
        item["stock_name"] = item["stock_name"] or p["stock_name"]
        item["buy_amt"] += buy_amt
        item["sell_amt"] += sell_amt
        item["last"] = max(item["last"], last)
        # 剩餘% 的分母：這段期間有進出的所有權證「本輪」買進張數（已賣光的權證也算），
        # 否則只剩幾檔沒賣過的權證時會顯示 100%，和旁邊的買進／賣出欄對不起來
        if not p["expired"]:
            item["cycle"] += p["cycle_bought"]
        if holding:
            item["remaining"] += p["remaining"]
            item["cost"] += p["remaining_cost"]
            item["warrants"] += 1
        elif p["expired"]:
            item["expired"] += 1
    codes_by_stock: Dict[str, List[str]] = defaultdict(list)
    for _, row in events.iterrows():
        codes_by_stock[row["stock_code"]].append(row["event_code"])
    rows = []
    for code, item in stocks.items():
        label = f"{item['stock_name']}（{code}）" if item["stock_name"] else code
        pct = item["remaining"] / item["cycle"] * 100 if item["cycle"] else 0.0
        state = (f"持有 {_lots_text(item['remaining'])}" if item["remaining"] > 0
                 else "已到期" if item["expired"] else "已出清")
        rows.append({"stock_code": code, "stock_name": item["stock_name"], "label": label,
                     "event_codes": _event_codes_text(codes_by_stock.get(code, [])),
                     "buy_amount": item["buy_amt"], "buy_amount_text": _plain_money(item["buy_amt"]) if item["buy_amt"] else "-",
                     "sell_amount": item["sell_amt"], "sell_amount_text": _plain_money(item["sell_amt"]) if item["sell_amt"] else "-",
                     "remaining_lots": round(item["remaining"] / 1000), "remaining_lots_text": _lots_text(item["remaining"]) if item["remaining"] else "0",
                     "remaining_pct": round(pct), "remaining_cost": item["cost"],
                     "remaining_cost_text": _plain_money(item["cost"]) if item["cost"] else "0",
                     "holding_warrants": item["warrants"], "last_buy_date": item["last"].replace("-", "/"), "state": state})
    buys = sorted([r for r in rows if r["buy_amount"]], key=lambda r: -r["buy_amount"])
    holds = sorted([r for r in rows if r["remaining_lots"] > 0], key=lambda r: -r["remaining_cost"])
    table = buys + [r for r in rows if not r["buy_amount"]]
    table.sort(key=lambda r: (-r["buy_amount"], -r["remaining_cost"]))
    recent = events.sort_values("event_date", ascending=False).head(8) if not events.empty else events
    total_buy = sum(r["buy_amount"] for r in rows)
    total_sell = sum(r["sell_amount"] for r in rows)
    total_cost = sum(r["remaining_cost"] for r in rows)
    return {
        "found": True, "source": "store", "branch": canonical, "requested_days": requested, "trading_days": days,
        "period_start": ctx["start"].strftime("%Y/%m/%d"), "period_end": ctx["end"].strftime("%Y/%m/%d"),
        "period": f"{ctx['start'].strftime('%Y/%m/%d')}～{ctx['end'].strftime('%Y/%m/%d')}（{days} 個交易日）",
        "store_date": pos["store_max"], "gap_dates": pos["gap_dates"], "data_note": _store_notes(pos),
        "event_count": int(len(events)),
        "buy_amount_text": _plain_money(total_buy) if total_buy else "0",
        "sell_amount_text": _plain_money(total_sell) if total_sell else "0",
        "holding_warrants": int(sum(r["holding_warrants"] for r in rows)),
        "holding_cost_text": _plain_money(total_cost) if total_cost else "0",
        "buy_stocks": buys[:8], "hold_stocks": holds[:8], "stocks": table[:10],
        "recent_events": [{"stock_label": (stocks.get(r["stock_code"]) or {}).get("stock_name") or r["stock_code"],
                           "event": r["event_code"], "event_date": _fmt_date(r["event_date"])} for _, r in recent.iterrows()],
        "available": bool(rows),
        "reason": "" if rows else f"近 {days} 個交易日，{canonical} 沒有權證買賣，也沒有持有中的部位",
        "data_source": "權證分點歷史庫（逐日逐檔買賣）＋Sheet（每日賣出明細、A～E 事件）",
        "definition_note": "買進／賣出＝這段期間全部權證買賣（賣出為市值，含損益）；剩餘張數以 FIFO 計；剩餘成本＝剩下部位的買進成本；已到期權證不算持有",
    }


def get_branch_event_window(branch_name: str, days: int = CHIPS_DAYS) -> Dict[str, Any]:
    """分點近 N 日權證布局：優先用權證分點歷史庫（精確張數）；歷史庫還沒同步時退回 A～E 事件表算法。"""
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    requested = max(1, int(days or CHIPS_DAYS))
    result = _event_window_from_store(canonical, requested, min(requested, BRANCH_WINDOW_MAX_DAYS))
    return result if result is not None else _event_window_from_events(branch_name, days)


# ---------- 權證明細：天期、價內外、估算槓桿 ----------

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def estimate_leverage(spot: Optional[float], strike: Optional[float], days: Optional[int], sigma: Optional[float],
                      call: bool) -> Optional[float]:
    """Black-Scholes 實質槓桿＝|Delta|×標的價÷權證理論價（行使比例會互相抵消）。波動率用標的歷史波動率代替，屬估算值。"""
    if not spot or not strike or not sigma or not days or days <= 0 or spot <= 0 or strike <= 0 or sigma <= 0:
        return None
    t = days / 365.0
    d1 = (math.log(spot / strike) + 0.5 * sigma * sigma * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    price = spot * _norm_cdf(d1) - strike * _norm_cdf(d2) if call else strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
    delta = _norm_cdf(d1) if call else _norm_cdf(d1) - 1.0
    return abs(delta) * spot / price if price > spot * 1e-6 else None


def bs_value(spot, strike, days, sigma, call: bool) -> Optional[float]:
    """Black-Scholes 理論價（每單位標的）；估算報酬用，參數不全回 None。"""
    if not spot or not strike or not sigma or not days or days <= 0 or spot <= 0 or strike <= 0 or sigma <= 0:
        return None
    t = days / 365.0
    d1 = (math.log(spot / strike) + 0.5 * sigma * sigma * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    return spot * _norm_cdf(d1) - strike * _norm_cdf(d2) if call else strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def _closes(stock_code: str) -> Dict[str, float]:
    """標的收盤（YYYY-MM-DD → 收盤），讀本地底庫／既有日K快取；失敗回空。"""
    try:
        frame = _load_price_bundle(stock_code)["closed_df"]
        return {pd.Timestamp(d).strftime("%Y-%m-%d"): float(v) for d, v in frame["Close"].dropna().items()}
    except Exception as exc:
        print(f"⚠️ {stock_code} 權證估算略過（取不到標的價格）：{type(exc).__name__}: {exc}", flush=True)
        return {}


def _price_on(closes: Dict[str, float], day: str) -> Tuple[Optional[float], Optional[float]]:
    """某日（含）以前最後一個收盤，與到那天為止的 60 日年化歷史波動率。"""
    dates = [d for d in sorted(closes) if d <= day]
    if not dates:
        return None, None
    series = [closes[d] for d in dates[-61:]]
    rets = [math.log(b / a) for a, b in zip(series[:-1], series[1:]) if a > 0 and b > 0]
    if len(rets) < 20:
        return series[-1], None
    mean = sum(rets) / len(rets)
    sigma = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets)) * math.sqrt(252)
    return series[-1], sigma


def _tier(value: Optional[float], low: float, high: float, names: str) -> str:
    if value is None:
        return ""
    return names[0] if value < low else names[2] if value > high else names[1]


def _warrant_metrics(p: Dict[str, Any], closes: Dict[str, float], buy_day: str, today: str) -> Dict[str, Any]:
    meta = p.get("meta") or {}
    call = "售" not in str(meta.get("type") or p.get("name") or "")
    strike, expiry = meta.get("strike"), meta.get("expiry") or ""
    out: Dict[str, Any] = {"call": call}

    def at(day: str) -> Dict[str, Any]:
        spot, sigma = _price_on(closes, day)
        days_left = (pd.Timestamp(expiry) - pd.Timestamp(day)).days if expiry else None
        money = None
        if spot and strike:
            money = (spot / strike - 1) * 100 if call else (strike / spot - 1) * 100
        lev = estimate_leverage(spot, strike, days_left, sigma, call)
        return {"spot": spot, "sigma": sigma, "days": days_left, "money": money, "leverage": lev}
    if buy_day:
        out["buy"] = at(buy_day)
    out["now"] = at(today)
    # 09-30 估算報酬：買進日與今天的理論價比（同一個波動率，發行商定價偏差大致抵銷）；剩 ≤5 天不估
    b, n = out.get("buy") or {}, out["now"]
    if b.get("sigma") and (n.get("days") or 0) > 5:
        v0 = bs_value(b.get("spot"), strike, b.get("days"), b["sigma"], call)
        v1 = bs_value(n.get("spot"), strike, n.get("days"), b["sigma"], call)
        if v0 and v1 is not None and v0 > (b.get("spot") or 0) * 1e-4:
            out["est_return"] = (v1 / v0 - 1) * 100
    return out


def _sheet_event_warrant_costs(branch: str, stock_code: str = "") -> Dict[Tuple[str, str, str], Tuple[float, float]]:
    """Sheet「快取_TOP15部位明細」：(標的, 權證, 事件日) → (原始成本, 剩餘股數)。
    歷史庫落後時用來補最新事件的逐檔金額；讀不到回傳空 dict，不讓主要回答失敗。"""
    kf = core()
    try:
        df = read_sheet_table("快取_TOP15部位明細")["df"]
    except ToolDataError as exc:
        print(f"⚠️ 快取_TOP15部位明細略過：{exc}", flush=True)
        return {}
    need = {"分點", "標的股", "事件日", "權證代號", "原始成本", "剩餘股數"}
    if df.empty or not need.issubset(df.columns):
        return {}
    rows = df[df["分點"].map(kf.normalize_branch_name) == branch]
    if stock_code:
        rows = rows[rows["標的股"].map(kf._normalize_stock_name_code_key) == stock_code]
    out: Dict[Tuple[str, str, str], Tuple[float, float]] = {}
    for _, row in rows.iterrows():
        day = _parse_sheet_date(row["事件日"])
        if day is None:
            continue
        key = (kf._normalize_stock_name_code_key(row["標的股"]), _clean_cell(row["權證代號"]), day.strftime("%Y-%m-%d"))
        out[key] = (_count_value(row["原始成本"]) or 0.0, _count_value(row["剩餘股數"]) or 0.0)
    return out


MINOR_WARRANT_AMOUNT = 100_000   # 同事件非最大單筆權證，當天買進金額 < 10 萬視為零星、不進明細表


def _warrant_detail_from_store(canonical: str, requested: int, days: int, stock_code: str = "") -> Optional[Dict[str, Any]]:
    ctx = _store_window(canonical, days)
    if ctx is None:
        return None
    pos, s, e, events = ctx["pos"], ctx["s"], ctx["e"], ctx["events"]
    code = core()._normalize_stock_name_code_key(stock_code) if stock_code else ""
    today = taipei_now().strftime("%Y-%m-%d")
    # 以 Sheet A～E 事件為準：只列視窗內事件的權證清單（事件的標的、金額、狀態都照 Sheet），
    # 剩餘張數才用歷史庫 FIFO 對；歷史庫對不到的權證（新掛牌、歷史庫落後）顯示事件表狀態。
    # 未達事件門檻的零星買進不進表格，只計數寫在註解。
    import warrant_store
    event_codes: Dict[str, List[str]] = defaultdict(list)       # 每檔權證出現在哪些事件
    stock_events: Dict[str, List[str]] = defaultdict(list)      # 每檔標的的事件（一筆事件只算一次）
    event_warrants: Dict[Tuple[str, str], Dict[str, Any]] = {}
    store_max = str(pos.get("store_max") or "")
    day_amount: Dict[Tuple[str, str], float] = {}                # (權證, 日期) → 歷史庫當天買進金額
    for p in pos["positions"].values():
        for d in p["days"]:
            key = (p["warrant"], str(d[0])[:10].replace("/", "-"))
            day_amount[key] = day_amount.get(key, 0.0) + float(d[3] or 0)
    minor_skipped = 0
    pending_codes: List[str] = []
    sheet_costs: Optional[Dict[Tuple[str, str, str], Tuple[float, float]]] = None
    sheet_left: Dict[Tuple[str, str], float] = {}                # 歷史庫沒有時，Sheet 部位明細的剩餘股數
    for _, row in events.sort_values("event_date").iterrows():
        if code and row["stock_code"] != code:
            continue
        stock_events[row["stock_code"]].append(row["event_code"])
        max_code = _clean_cell(row.get("max_single_warrant", "")).split(" ")[0]
        day = _fmt_date(row["event_date"]).replace("/", "-")
        items = _warrant_items(row)
        for wcode, wname in items:
            minor_candidate = len(items) > 1 and bool(max_code) and wcode != max_code   # 不知道哪檔是最大單筆時不過濾
            if day > store_max:
                # 歷史庫還沒更新到事件日：改用 Sheet「快取_TOP15部位明細」的逐檔成本；Sheet 也沒有才照列並註明
                if sheet_costs is None:
                    sheet_costs = _sheet_event_warrant_costs(canonical, code)
                hit = sheet_costs.get((row["stock_code"], wcode, day))
                if hit is None:
                    if minor_candidate and wcode not in pending_codes:
                        pending_codes.append(wcode)
                elif minor_candidate and hit[0] < MINOR_WARRANT_AMOUNT:
                    minor_skipped += 1                # 零星（例：640 萬事件裡只買 2 張）不列
                    continue
                else:
                    sheet_left[(row["stock_code"], wcode)] = sheet_left.get((row["stock_code"], wcode), 0.0) + hit[1]
            elif minor_candidate and day_amount.get((wcode, day), 0.0) < MINOR_WARRANT_AMOUNT:
                # 同一事件常順手買幾張別檔：事件表只有最大單筆的金額，其他檔用歷史庫當天金額判斷
                minor_skipped += 1
                continue
            event_codes[wcode].append(row["event_code"])
            info = event_warrants.setdefault((row["stock_code"], wcode), {"name": wname, "amount": 0.0, "last": "", "state": "",
                                                                         "lots": 0.0, "lots_exact": True})
            # 事件張數只有「單一權證事件」才能歸到這檔；同一筆事件買好幾檔時張數無法拆分
            if len(items) == 1:
                info["lots"] += float(row.get("lots") or 0.0)
            else:
                info["lots_exact"] = False
            info["name"] = info["name"] or wname
            info["last"] = max(info["last"], day)
            info["state"] = _event_state(row)                     # 依事件日排序，最後一筆事件的狀態為準
            if wcode == max_code:
                info["amount"] += float(row.get("max_single_amount") or 0.0)   # 事件表只有最大單筆權證有金額
    by_code: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for p in pos["positions"].values():
        by_code[p["warrant"]].append(p)
    stock_name_map = warrant_store.stock_names()[0]
    store_missing: List[str] = []
    bought: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for (stock, wcode), info in event_warrants.items():
        # 10-25：權證代號會回收重用（例：7711 事件的權證被配到同代號的「元債2X」權證）。
        # 只接受標的相同的歷史庫部位；歷史庫沒寫標的時，名稱要含標的股名才算。都不符就改用事件表資料。
        p = store_position_for(by_code.get(wcode, []), stock, stock_name_map.get(stock, ""))
        last_store = max((str(d[0])[:10].replace("/", "-") for d in p["days"]), default="") if p is not None else ""
        if p is not None and p["remaining"] <= 0 and info["last"] > last_store:
            # 事件表比歷史庫新（例：10/02 事件買進、歷史庫還沒收到）：歷史庫看到的是舊一輪已賣完，
            # 不能標「已出清」，改用事件表狀態（和上方分點動向表一致）
            p = None
        if p is not None:
            buy_sh, _, buy_amt, _, _ = _window_sums(p, s, e)
            p = dict(p, stock=stock, name=p["name"] or info["name"],
                     stock_name=p["stock_name"] or stock_name_map.get(stock, ""))
        else:
            # 歷史庫沒有這檔（新掛牌權證可能還沒被收進歷史庫）：張數改用 Sheet 事件表。
            # 只有「都是單一權證事件、狀態仍是持有（沒有減碼／出清）」時，事件張數加總就是剩餘張數；否則只顯示狀態。
            buy_sh, buy_amt = 0.0, 0.0
            lots = info["lots"] * 1000 if info["lots_exact"] and info["state"] == "持有" else 0.0
            if (stock, wcode) in sheet_left and info["state"] == "持有":
                lots = sheet_left[(stock, wcode)]                    # Sheet 部位明細有逐檔剩餘股數
            store_missing.append(wcode)
            meta_one = warrant_store.meta([wcode]).get(wcode, {})
            p = {"warrant": wcode, "stock": stock, "stock_name": stock_name_map.get(stock, ""),
                 "name": warrant_display_name(stock, stock_name_map.get(stock, ""), meta_one, {"name": info["name"]})
                         or ("" if stock_name_map.get(stock, "") else info["name"]),
                 "remaining": lots, "cycle_bought": lots, "expired": False, "event_only": True, "meta": meta_one}
        bought[stock].append({"p": p, "buy_sh": buy_sh, "buy_amt": info["amount"] or buy_amt, "last": info["last"],
                              "event_state": info["state"]})
    others: Dict[str, int] = defaultdict(int)                  # 視窗內有買、但不在任何事件清單的零星權證
    for p in pos["positions"].values():
        if (p["stock"], p["warrant"]) in event_warrants or p["warrant"] in {w for _, w in event_warrants}:
            continue
        if (not code or p["stock"] == code) and _window_sums(p, s, e)[0] > 0:
            others[p["stock"]] += 1
    order = sorted(bought, key=lambda k: -sum(x["buy_amt"] for x in bought[k]))
    group_limit, warrant_limit = (1, 20) if code else (4, 6)
    habit = {"call": 0, "put": 0, "tenor": [], "money": [], "lev": []}
    groups, hidden, near_expiry = [], [], []
    for index, stock in enumerate(order):
        items = sorted(bought[stock], key=lambda x: (x["buy_amt"], x["last"]), reverse=True)   # 事件金額大的在前
        label = f"{items[0]['p']['stock_name']}（{stock}）" if items[0]["p"]["stock_name"] else stock
        if index >= max(group_limit, 6):
            hidden.append(label)      # 習慣統計只取買進金額前 6 檔標的（每檔要讀一次標的價格）
            continue
        closes = _closes(stock) if not stock.startswith("~") else {}
        spot_now, sigma_now = _price_on(closes, today) if closes else (None, None)
        rows = []
        for x in items:
            p = x["p"]
            if p["warrant"].startswith("~"):
                metrics = {"call": True, "now": {}}
            else:
                metrics = _warrant_metrics(p, closes, x["last"], today)
            buy = metrics.get("buy") or {}
            if not p["warrant"].startswith("~"):
                habit["call" if metrics["call"] else "put"] += 1
                for key, value in (("tenor", buy.get("days")), ("money", buy.get("money")), ("lev", buy.get("leverage"))):
                    if value is not None:
                        habit[key].append(value)
            now = metrics.get("now") or {}
            holding = p["remaining"] > 0 and not p["expired"]
            if holding and now.get("days") is not None and now["days"] <= 30:
                near_expiry.append(f"{p['warrant']} {p['name']}（剩 {now['days']} 天）")
            rows.append({
                "warrant_code": "" if p["warrant"].startswith("~") else p["warrant"], "warrant_name": p["name"],
                "call": metrics["call"], "event_codes": _event_codes_text(event_codes.get(p["warrant"], [])),
                "last_buy_date": x["last"].replace("-", "/"), "buy_lots": round(x["buy_sh"] / 1000),
                "remaining_lots": round(p["remaining"] / 1000) if holding else 0,
                "remaining_text": (_lots_text(p["remaining"]) if holding else "已到期" if p["expired"]
                                   else x["event_state"] if p.get("event_only") else "已出清"),
                "remaining_pct": round(p["remaining"] / p["cycle_bought"] * 100) if holding and p["cycle_bought"] else 0,
                "days_left": now.get("days"), "tenor_tier": _tier(now.get("days"), 60, 180, "短中長"),
                "moneyness_now": _num(now.get("money"), 1), "leverage_now": _num(now.get("leverage"), 1),
                "leverage_tier": _tier(now.get("leverage"), 4, 8, "低中高"),
                "tenor_at_buy": buy.get("days"), "moneyness_at_buy": _num(buy.get("money"), 1),
                "leverage_at_buy": _num(buy.get("leverage"), 1),
                "est_return_pct": _num(metrics.get("est_return"), 1) if holding else None})
        if len(groups) >= group_limit:
            hidden.append(label)
            continue
        remaining = sum(x["p"]["remaining"] for x in items if x["p"]["remaining"] > 0 and not x["p"]["expired"])
        # 歷史庫沒有張數、但事件表仍持有／只減碼：整組不能寫「已全部賣出」
        event_open = any(x["p"].get("event_only") and not str(x["event_state"]).startswith("出清") for x in items)
        groups.append({"stock_code": stock, "label": label,
                       # 同一筆事件常同時買好幾檔權證，標題要數「事件」不是「權證×事件」，否則次數會被灌大
                       "event_codes": _event_codes_text(stock_events.get(stock, [])),
                       "buy_amount_text": _plain_money(sum(x["buy_amt"] for x in items)),
                       "remaining_text": _lots_text(remaining) if remaining else "持有中" if event_open else "已全部賣出",
                       "spot": _num(spot_now, 2), "sigma_pct": _num(sigma_now * 100 if sigma_now else None, 0),
                       "warrant_count": len(rows), "warrants": rows[:warrant_limit], "other_warrants": others.get(stock, 0)})
    median = lambda xs: float(pd.Series(xs).median()) if xs else None
    # Sheet 只抓認購（不抓認售），不顯示認購／認售；改列這段期間買進的權證檔數
    habits = {"warrant_count": sum(len(v) for v in bought.values()),
              "tenor_at_buy_median": _num(median(habit["tenor"]), 0),
              "moneyness_at_buy_median": _num(median(habit["money"]), 1),
              "leverage_at_buy_median": _num(median(habit["lev"]), 1)}
    return {
        "found": True, "source": "store", "branch": canonical, "stock_code": code, "requested_days": requested,
        "trading_days": days, "period_start": ctx["start"].strftime("%Y/%m/%d"), "period_end": ctx["end"].strftime("%Y/%m/%d"),
        "store_date": pos["store_max"], "data_note": _store_notes(pos),
        "warrant_count": sum(len(v) for v in bought.values()), "groups": groups, "hidden_stocks": hidden,
        "minor_skipped": minor_skipped, "pending_codes": pending_codes,
        "habits": habits, "near_expiry_holdings": near_expiry[:6], "available": bool(groups),
        "other_warrants": int(sum(others.values())),
        "store_missing": store_missing,     # 歷史庫沒有、張數依 Sheet 事件表的權證
        "reason": "" if groups else f"近 {days} 個交易日，{canonical}" + (f" 在 {code}" if code else "") + " 沒有 A～E 權證事件",
        "data_source": "Sheet A～E 事件的權證清單＋權證分點歷史庫（剩餘張數）＋權證基本資料＋標的日K",
        "definition_note": ("天期＝距到期日天數；價內外＝標的價相對履約價；估算槓桿用標的近 60 日歷史波動率套 Black-Scholes，"
                            "不是市場實際隱含波動率；習慣統計用買進當下（最近一次買進日）的數值"),
    }


def warrant_display_name(stock: str, stock_name: str, meta_info: Dict[str, Any], history: Dict[str, Any]) -> str:
    """權證顯示名稱：目前掛牌的基本資料（標的相同）優先；否則用歷史庫／事件表名稱，但名稱要含標的股名才採用，
    避免代號回收後顯示成上一檔權證的名稱。都不符合回空字串（呼叫端自行決定備援）。"""
    meta_stock = str((meta_info or {}).get("stock") or "").strip()
    meta_stock_name = str((meta_info or {}).get("stock_name") or "").strip()
    if (meta_info or {}).get("name") and ((meta_stock and meta_stock == str(stock)) or
                                         (not meta_stock and meta_stock_name and meta_stock_name == stock_name)):
        return str(meta_info["name"])
    name = str((history or {}).get("name") or "")
    if name and (not stock_name or stock_name in name):
        return name
    return ""


def store_position_for(candidates: List[Dict[str, Any]], stock: str, stock_name: str = "") -> Optional[Dict[str, Any]]:
    """歷史庫裡同一個權證代號可能屬於不同標的（代號回收）：先找標的相同的部位；
    標的欄空白時，權證名稱要含標的股名才採用；其餘一律不配對（不可「只有一筆就拿來用」）。"""
    same = next((x for x in candidates if str(x.get("stock") or "") == str(stock)), None)
    if same is not None:
        return same
    if stock_name:
        return next((x for x in candidates if not x.get("stock") and stock_name in str(x.get("name") or "")), None)
    return None


def get_branch_warrant_detail(branch_name: str, days: int = CHIPS_DAYS, stock_code: str = "") -> Dict[str, Any]:
    """分點近 N 日買了哪些權證：優先用權證分點歷史庫（剩餘張數＋天期／價內外／估算槓桿）；沒同步時退回事件表權證清單。"""
    canonical, candidates = resolve_branch(branch_name)
    if not canonical:
        return {"found": False, "query": branch_name, "candidates": candidates, "reason": "找不到唯一符合的分點"}
    requested = max(1, int(days or CHIPS_DAYS))
    result = _warrant_detail_from_store(canonical, requested, min(requested, BRANCH_WINDOW_MAX_DAYS), stock_code)
    return result if result is not None else _warrant_detail_from_events(branch_name, days, stock_code)


# ---------- 10-20：權證分點觀察（AI 解讀用的關鍵分點重點） ----------

INSIGHT_SELECTED_MAX = 2        # 精選五分點最多講幾個
INSIGHT_OTHER_MAX = 1           # 其他值得關注的分點最多幾個（這檔沒有精選五分點時放寬到 2 個）
INSIGHT_SMALL_SAMPLE = 20       # 勝率樣本少於這個數要提醒
INSIGHT_RECENT_DAYS = 10        # 「最近幾天」的事件：近 N 個交易日內
INSIGHT_RECENT_MAX = 3


def _median(values: List[float]) -> Optional[float]:
    values = [float(v) for v in values if v is not None and v == v]
    return float(pd.Series(values).median()) if values else None


def _day_str(value: Any) -> str:
    return pd.Timestamp(value).strftime("%Y-%m-%d")


class _TradingDays:
    """交易日計數：這檔股票有日K的期間用實際交易日；更早或其他股票用平日扣掉已知休市日（颱風假等）。"""

    def __init__(self, stock_dates: List[str], first: str, last: str):
        self.stock_dates = stock_dates
        self.holidays: List[str] = []
        try:
            days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(first, last)]
            self.holidays = local_market_cache.market_closed_days(days)
        except Exception:
            self.holidays = []

    def between(self, start: Any, end: Any) -> Optional[int]:
        """start（不含）到 end（含）之間的交易日數。"""
        if start is None or end is None or pd.isna(start) or pd.isna(end):
            return None
        a, b = _day_str(start), _day_str(end)
        if self.stock_dates and self.stock_dates[0] <= a:
            return sum(1 for d in self.stock_dates if a < d <= b)
        return int(np.busday_count(pd.Timestamp(a).date() + timedelta(days=1), pd.Timestamp(b).date() + timedelta(days=1),
                                   holidays=self.holidays))


def _close_on(closes: Dict[str, float], dates: List[str], day: Any) -> Optional[float]:
    key = _day_str(day)
    before = [d for d in dates if d <= key]
    return closes[before[-1]] if before else None


def _top15_actual_returns(stock_code: str) -> Dict[str, Dict[str, Any]]:
    """Sheet「快取_TOP15部位明細」：分點 → 持有中部位的權證實際報酬（剩餘成本、未實現損益，用統計日權證價格）。
    只涵蓋近 40 個交易日內的事件；讀不到回空。"""
    kf = core()
    try:
        df = read_sheet_table("快取_TOP15部位明細")["df"]
    except Exception as exc:
        print(f"⚠️ 權證分點觀察｜部位明細略過：{type(exc).__name__}: {exc}", flush=True)
        return {}
    need = {"分點", "標的股", "剩餘股數", "剩餘成本", "未實現損益"}
    if df.empty or not need.issubset(df.columns):
        return {}
    rows = df[df["標的股"].map(kf._normalize_stock_name_code_key) == stock_code]
    out: Dict[str, Dict[str, Any]] = {}
    for _, row in rows.iterrows():
        remaining, cost = _count_value(row["剩餘股數"]) or 0.0, _count_value(row["剩餘成本"]) or 0.0
        pnl = _count_value(row["未實現損益"])
        if remaining <= 0 or cost <= 0 or pnl is None:
            continue
        rec = out.setdefault(kf.normalize_branch_name(row["分點"]), {"cost": 0.0, "pnl": 0.0, "lots": 0,
                                                                   "price_date": "", "by_event": {}})
        rec["cost"] += cost
        rec["pnl"] += pnl
        rec["lots"] += 1
        rec["price_date"] = max(rec["price_date"], str(_clean_cell(row.get("最新價格日期", ""))))
        day = _parse_sheet_date(row.get("事件日", "")) if "事件日" in rows.columns else None
        if day is not None:
            one = rec["by_event"].setdefault(day.strftime("%Y-%m-%d"), [0.0, 0.0, ""])
            one[0] += cost
            one[1] += pnl
            one[2] = max(one[2], str(_clean_cell(row.get("最新價格日期", ""))))
    return out


def _is_day_trader(rows: pd.DataFrame) -> bool:
    """這個分點在這檔股票：已出清事件超過一半是隔日衝（DAYTRADE_MAX_HOLD_DAYS 個交易日內出清）。"""
    exited = rows[rows["status"] == "已出清"]
    if exited.empty:
        return False
    return int(_day_trade_mask(exited).sum()) * 2 > len(exited)


def warrant_branch_insights(stock_code: str, chips: Dict[str, Any]) -> Dict[str, Any]:
    """關鍵分點觀察（給 AI 用）：精選五分點優先，其他分點只有值得關注才列；隔日衝分點排除。
    只讀本機與已預讀的資料：Sheet 事件表、Sheet 部位明細、本地日K、權證歷史庫；不同步、不連網。拿不到的欄位就省略。"""
    code = core()._normalize_stock_name_code_key(stock_code)
    events = load_abcde_event_rows()["events"]
    closes = _closes(code)
    dates = sorted(closes)
    last_close = closes[dates[-1]] if dates else None
    today = dates[-1] if dates else taipei_now().strftime("%Y-%m-%d")
    high, selected = display_branch_set()
    in_stock = events[events["stock_code"] == code]
    names = [b["branch"] for b in chips.get("branches") or [] if b.get("branch")]
    chip_rows = {b["branch"]: b for b in chips.get("branches") or [] if b.get("branch")}
    first = min([pd.Timestamp(v) for v in events[events["branch"].isin(names)]["event_date"].dropna()] or [pd.Timestamp(today)])
    trading = _TradingDays(dates, _day_str(first), today)
    actual = _top15_actual_returns(code)
    excluded: List[str] = []
    candidates = []
    for name in names:
        mine = in_stock[in_stock["branch"] == name].sort_values("event_date")
        if mine.empty:
            continue
        if _is_day_trader(mine):
            excluded.append(name)
            continue
        holding = mine[mine["status"] != "已出清"]
        exited = mine[mine["status"] == "已出清"]
        last_exit = exited["exit_date"].max() if not exited.empty else None
        reentry = bool(last_exit is not None and not holding.empty and (holding["event_date"] > last_exit).any())
        big = bool(mine["event_code"].isin(["D", "E"]).any())
        is_selected, is_high = name in selected, name in high
        notable = reentry or big or (is_high and not holding.empty)
        if not (is_selected or notable):
            continue
        candidates.append({"name": name, "mine": mine, "holding": holding, "exited": exited, "last_exit": last_exit,
                           "reentry": reentry, "big": big, "selected": is_selected, "high": is_high,
                           "latest": mine["event_date"].max()})
    order = lambda c: (-pd.Timestamp(c["latest"]).value, -(not c["holding"].empty), -c["reentry"])   # 10-20：最近有動作的先講
    chosen_selected = sorted([c for c in candidates if c["selected"]], key=order)[:INSIGHT_SELECTED_MAX]
    other_max = INSIGHT_OTHER_MAX if chosen_selected else INSIGHT_SELECTED_MAX
    chosen_other = sorted([c for c in candidates if not c["selected"]],
                          key=lambda c: (-c["reentry"], -c["big"], -(not c["holding"].empty), -pd.Timestamp(c["latest"]).value))[:other_max]
    out = []
    # 10-20：輸出依最近事件日排序（精選五分點只影響入選，不標示給 AI）
    for c in sorted(chosen_selected + chosen_other, key=lambda c: -pd.Timestamp(c["latest"]).value):
        name, holding, exited = c["name"], c["holding"], c["exited"]
        chip = chip_rows.get(name) or {}
        row: Dict[str, Any] = {"branch": name, "is_high_win_rate": c["high"],
                               "status": "持有中" if not holding.empty else "已出清",
                               "latest_event_date": _day_str(c["latest"]).replace("-", "/")}
        since = trading.between(c["latest"], today)
        if since is not None:
            row["trading_days_since_latest_event"] = since
        rec = actual.get(name) or {}
        recent = []
        for _, ev in c["mine"].sort_values("event_date", ascending=False).iterrows():
            gap = trading.between(ev["event_date"], today)
            if gap is None or gap > INSIGHT_RECENT_DAYS or len(recent) >= INSIGHT_RECENT_MAX:
                break
            item = {"date": _day_str(ev["event_date"]).replace("-", "/"), "event": ev.get("event_code"),
                    "buy_amount_text": _money_text(ev.get("buy_amount")), "status": ev.get("status"),
                    "trading_days_since_buy": gap}
            one = (rec.get("by_event") or {}).get(_day_str(ev["event_date"]))
            if one and one[0] > 0 and ev.get("status") != "已出清":
                item["warrant_return_pct"] = round(one[1] / one[0] * 100, 1)
                if one[2]:
                    item["warrant_price_date"] = one[2]
            recent.append(item)
        if recent:
            row["recent_events"] = recent
        # 10-20：這一波（上次出清後到現在）的規模，金額由程式加總（AI 不能自己加總）
        wave = c["mine"][c["mine"]["event_date"] > c["last_exit"]] if c["last_exit"] is not None else c["mine"]
        if len(wave) >= 2:
            total = float(pd.to_numeric(wave["buy_amount"], errors="coerce").fillna(0).sum())
            row["wave"] = {"buy_count": int(len(wave)), "buy_total_text": _money_text(total),
                           "first_date": _day_str(wave["event_date"].min()).replace("-", "/"),
                           "last_date": _day_str(wave["event_date"].max()).replace("-", "/"),
                           "all_holding": bool((wave["status"] != "已出清").all()),
                           "after_exit": c["last_exit"] is not None}
        reasons = [r for r, ok in (("出清後又買回", c["reentry"]), ("有 D／E 大額事件", c["big"]),
                                   ("高勝率且持有中", c["high"] and not holding.empty)) if ok]
        if reasons and not c["selected"]:
            row["why_notable"] = "、".join(reasons)
        sample = chip.get("overall_sample_included")
        if chip.get("overall_win_rate_background") is not None:
            row["overall_win_rate"] = chip.get("overall_win_rate_background")
            if sample is not None and float(sample) < INSIGHT_SMALL_SAMPLE:
                row["small_sample"] = int(float(sample))
        if not holding.empty:
            # 10-20：只給持有筆數；「從最早一筆算的持有天數、股價進場位置、全部部位加總報酬」會被 AI 接到最近那一筆上，不給
            row["holding_events"] = int(len(holding))
            try:
                detail = get_branch_warrant_detail(name, CHIPS_DAYS, code)
            except Exception as exc:
                detail = {}
                print(f"⚠️ 權證分點觀察｜{name}｜權證明細略過：{type(exc).__name__}: {exc}", flush=True)
            warrants = [w for g in detail.get("groups") or [] if g.get("stock_code") == code
                        for w in g.get("warrants") or [] if (w.get("remaining_lots") or 0) > 0 and w.get("days_left") is not None]
            if warrants:
                row["warrants_holding"] = len(warrants)
                row["days_left_min"] = int(min(w["days_left"] for w in warrants))
                row["near_expiry_count"] = sum(1 for w in warrants if w["days_left"] <= 30)
                # 10-20：AI 常只寫「即將到期」不寫天數 → 程式組好句子讓它照抄
                row["expiry_note"] = (f"最近一檔權證剩 {row['days_left_min']} 天到期"
                                      + (f"，30 天內到期的有 {row['near_expiry_count']} 檔" if row["near_expiry_count"] > 1 else ""))
                money = _median([w.get("moneyness_now") for w in warrants])
                if money is not None:
                    row["moneyness_median_pct"] = round(money, 1)
        if c["last_exit"] is not None:
            last = exited[exited["exit_date"] == c["last_exit"]]
            ev = last.iloc[-1]
            row["last_exit_date"] = _day_str(ev["exit_date"]).replace("-", "/")
            held = trading.between(ev["event_date"], ev["exit_date"])
            if held is not None:
                row["last_exit_held_trading_days"] = held
            returns = [r for r in last["exit_return"] if r is not None and r == r]
            if returns:
                row["last_exit_warrant_return_pct"] = round(float(sum(returns) / len(returns)), 1)
            exit_close = _close_on(closes, dates, ev["exit_date"])
            if exit_close and last_close:
                row["stock_since_exit_pct"] = round((last_close / exit_close - 1) * 100, 1)
                if c["reentry"]:
                    rebuy = holding[holding["event_date"] > c["last_exit"]]["event_date"].min()
                    rebuy_close = _close_on(closes, dates, rebuy)
                    if rebuy_close:
                        row["rebuy_date"] = _day_str(rebuy).replace("-", "/")
                        row["rebuy_vs_exit_pct"] = round((rebuy_close / exit_close - 1) * 100, 1)
        history = events[(events["branch"] == name) & (events["status"] == "已出清")]
        if not history.empty:
            spans = [trading.between(r["event_date"], r["exit_date"]) for _, r in history.iterrows()]
            median_days = _median(spans)
            if median_days is not None:
                row["past_median_holding_trading_days"] = round(median_days)
            staged = int(((history["reduce_date"].notna()) & (history["reduce_date"] < history["exit_date"])).sum())
            row["exit_style"] = "多半分批減碼後出清" if staged * 2 >= len(history) else "多半一次出清"
            row["past_exits"] = int(len(history))
            if row.get("past_median_holding_trading_days") is not None:
                row["habit_note"] = (f"過去 {len(history)} 筆出清，平均持有約 {row['past_median_holding_trading_days']} 個交易日，"
                                     f"{row['exit_style']}")
        out.append(row)
    return {"stock_code": code, "stock_name": chips.get("stock_name", ""), "branches": out,
            "excluded_day_traders": excluded,
            "definition_note": ("天數一律是交易日；recent_events[].warrant_return_pct 是那一筆事件的權證實際報酬（截至 warrant_price_date）、"
                                "last_exit_warrant_return_pct 是上一波出清獲利（都用權證實際價格，含槓桿）；"
                                "stock_* 是股價位置，不是權證賺賠；價內外正＝價內、負＝價外")}


def chart_marks_for_stock(stock_code: str, dates: List[str], branch_name: str = "") -> Dict[str, Any]:
    """K 線標註用的分點買賣點（只讀 Sheet，不含報酬率）。

    指定分點時只標那些分點（可用逗號傳多個，例如本週精選的主力＋高品質分點）；
    否則只標「勝率統計總勝率 ≥ 高勝率門檻」的追蹤分點與精選五分點（本週精選也一樣）。
    買進＝A～E 事件日；出清／減碼＝該事件的 FIFO 出清日、減碼日（落在圖表區間內才標）。
    """
    if str(stock_code or "").strip().upper() in INDEX_CODES or str(stock_code or "").strip().upper() in FUTURES_CODES:
        return {"mode": "flow", "source": "index", "events": []}
    kf = core()
    if not dates:
        return {}
    code = kf._normalize_stock_name_code_key(stock_code)
    start, end = _parse_sheet_date(dates[0]), _parse_sheet_date(dates[-1])
    bundle = load_abcde_event_rows()
    events = bundle["events"]
    stock_rows = events[events["stock_code"] == code]
    rows = stock_rows[(stock_rows["event_date"] >= start) & (stock_rows["event_date"] <= end)]
    window_count = len(rows)
    if branch_name:
        targets = []
        for raw in [x for x in str(branch_name).split(",") if x.strip()]:
            canonical, _ = resolve_branch(raw)
            targets.append(canonical or kf.normalize_branch_name(raw))
        targets = list(dict.fromkeys(targets))
        rows = rows[rows["branch"].isin(targets)]
        rule = f"分點：{'、'.join(targets)}"
    else:
        high, selected = display_branch_set()
        rows = rows[rows["branch"].isin(high | selected)]
        rule = f"總勝率 {HIGH_WIN_RATE_PCT:g}% 以上的追蹤分點" + ("＋精選五分點" if selected else "")

    def in_window(value: Any) -> bool:
        return value is not None and not pd.isna(value) and start <= value <= end

    branch_count = len(rows)
    day_trades = _day_trade_mask(rows)
    if day_trades.any():
        rule += f"（已排除 {DAYTRADE_MAX_HOLD_DAYS} 個交易日內出清的隔日衝 {int(day_trades.sum())} 筆）"
    rows = rows[~day_trades]
    rows = rows.sort_values("event_date").tail(max(1, CHART_MARK_MAX_EVENTS))
    # 出清要「兩張表都對得上」：事件表有出清日，每日賣出明細當天該分點也真的有賣出金額。
    # 只信事件表的話，圖上會出現「已出清」但實際沒有對應賣出紀錄的矛盾（和分點動向表打架）。
    sells = _sell_rows(code)
    sell_amounts: Dict[Tuple[str, pd.Timestamp], float] = {}
    if not sells.empty:
        window = sells[(sells["_date"] >= start) & (sells["_date"] <= end)]
        for _, srow in window.iterrows():
            key = (str(srow["_branch"]), pd.Timestamp(srow["_date"]).normalize())
            sell_amounts[key] = sell_amounts.get(key, 0.0) + float(srow.get("_amount") or 0.0)

    cover_start, cover_end, cover_rows = sell_detail_coverage()

    def sell_state(branch: str, day: Any, own_amount: Any = None) -> Tuple[str, float]:
        """verified＝有賣出金額（事件表自己的欄位優先，其次每日賣出明細）｜
        uncovered＝早於賣出明細涵蓋範圍且事件表沒填金額｜missing＝該有卻沒有。"""
        if day is None or pd.isna(day):
            return "none", 0.0
        own = _amount_or_zero(own_amount)
        if own > 0:
            return "verified", own
        moment = pd.Timestamp(day).normalize()
        amount = float(sell_amounts.get((str(branch), moment), 0.0))
        if amount > 0:
            return "verified", amount
        if cover_start is not None and moment < cover_start:
            return "uncovered", 0.0
        return "missing", 0.0

    marks = []
    missing: List[str] = []
    verified_exits = uncovered_exits = reduce_marks = 0
    for no, (_, r) in enumerate(rows.iterrows(), 1):
        branch = str(r["branch"])
        exit_state, exit_amount = (sell_state(branch, r["exit_date"], r.get("exit_amount"))
                                   if in_window(r["exit_date"]) else ("none", 0.0))
        if exit_state == "missing":
            missing.append(f"{branch} {_fmt_date(r['exit_date'])}")
        show_exit = exit_state in ("verified", "uncovered")
        verified_exits += 1 if exit_state == "verified" else 0
        uncovered_exits += 1 if exit_state == "uncovered" else 0
        reduce_in_window = in_window(r["reduce_date"]) and _fmt_date(r["reduce_date"]) != _fmt_date(r["exit_date"])
        reduce_state, reduce_amount = (sell_state(branch, r["reduce_date"], r.get("reduce_amount"))
                                       if reduce_in_window else ("none", 0.0))
        reduce_ok = (reduce_state == "verified" and reduce_amount >= MIN_SELL_MARK_AMOUNT) or reduce_state == "uncovered"
        reduce_marks += 1 if reduce_ok else 0
        mark = {
            "no": no,
            "branch": branch,
            "event": r["event_code"],
            "buy_date": _fmt_date(r["event_date"]),
            "buy_amount_text": _money_text(r["buy_amount"]),
            "reduce_date": _fmt_date(r["reduce_date"]) if reduce_ok else "",
            "reduce_amount_text": _money_text(-reduce_amount) if reduce_amount else "",
            "exit_date": _fmt_date(r["exit_date"]) if show_exit else "",
            "exit_amount_text": _money_text(-exit_amount) if exit_amount else "",
            "exit_unverified": exit_state == "missing",
            "status": r["status"],
        }
        _apply_later_sells(mark, r, sells, start, end)
        marks.append(mark)
    if marks:
        print(f"✅ {code} 事件標註｜事件 {len(marks)} 筆｜已核對出清 {verified_exits} 筆｜"
              f"未涵蓋期間的出清 {uncovered_exits} 筆｜減碼 {reduce_marks} 筆"
              + (f"｜對不上的出清 {len(missing)} 筆（不標）" if missing else ""), flush=True)
    if uncovered_exits or missing:
        span = (f"{_fmt_date(cover_start)}～{_fmt_date(cover_end)}（{cover_rows:,} 列）"
                if cover_start is not None else "讀不到")
        print(f"ℹ️ {code} 每日賣出明細涵蓋 {span}；比這個範圍早的出清日無法對帳，仍依事件表標示", flush=True)
    if missing:
        print(f"⚠️ {code} 出清日在賣出明細涵蓋範圍內、卻沒有對應賣出紀錄，圖上不標為出清："
              + "、".join(missing[:6]), flush=True)
    reason = ""
    if not marks:
        if stock_rows.empty:
            reason = "事件資料內沒有這檔股票的 A～E 買進紀錄；不代表沒有其他權證交易。"
        elif not window_count:
            reason = f"這檔股票有 {len(stock_rows)} 筆 A～E 事件，但買進日都不在本圖日期範圍；目前標記以區間內買進事件為準。"
        elif not branch_count:
            reason = (f"圖表區間有 {window_count} 筆 A～E 事件，但沒有符合指定分點的事件。" if branch_name else
                      f"圖表區間有 {window_count} 筆 A～E 事件，但所屬分點未列入總勝率 {HIGH_WIN_RATE_PCT:g}% 以上或精選分點名單。"
                      "單一事件的調整後勝率不等於分點總勝率；勝率資料未取得也可能影響名單。")
        else:
            reason = f"符合分點條件的 {branch_count} 筆 A～E 事件皆屬 {DAYTRADE_MAX_HOLD_DAYS} 個交易日內出清，已依隔日衝排除規則略過。"
    return {"rule": rule, "events": marks, "data_latest_event_date": _fmt_date(bundle["latest_event_date"]),
            "empty_reason": reason,
            "filter_counts": {"stock_events": len(stock_rows), "in_window": window_count,
                              "eligible_branch": branch_count, "excluded_day_trades": int(day_trades.sum()),
                              "displayed": len(marks)}}


def _apply_later_sells(mark: Dict[str, Any], event: pd.Series, sells: pd.DataFrame, start: Any, end: Any) -> None:
    """事件表的減碼日／出清日只記第一次；圖表區間內之後的賣出用每日賣出明細補上（依「事件日」對應這筆事件）：
    單日賣出 ≥ MIN_SELL_MARK_AMOUNT 的日子都標減碼（reduce_dates）；事件買的權證全部都有「出清」紀錄時標出清（沿用事件編號）。
    後續動作欄改寫最新一次動作。"""
    if sells is None or sells.empty or "事件日" not in sells.columns:
        return
    event_day = pd.Timestamp(event["event_date"]).normalize()
    own = sells[(sells["_branch"] == mark["branch"]) & (sells["事件日"].map(_parse_sheet_date) == event_day)]
    own = own[(own["_date"] >= start) & (own["_date"] <= end)]
    if own.empty:
        return
    by_day = own.groupby(own["_date"].map(lambda d: pd.Timestamp(d).normalize()))["_amount"].sum()
    warrants = {code for code, _ in _warrant_items(event)}
    cleared = own[own.get("狀態", pd.Series("", index=own.index)).astype(str).str.contains("出清")]
    if not mark["exit_date"] and warrants and warrants <= set(cleared.get("權證代號", pd.Series(dtype=str)).astype(str).str.strip()):
        day = pd.Timestamp(cleared["_date"].max()).normalize()
        mark["exit_date"] = _fmt_date(day)
        mark["exit_amount_text"] = _money_text(-float(by_day.get(day, 0.0)))
        mark["exit_unverified"] = False
    exit_day = mark["exit_date"]
    reduces = [(day, amount) for day, amount in by_day.items()
               if amount >= MIN_SELL_MARK_AMOUNT and _fmt_date(day) != exit_day]
    if reduces:
        mark["reduce_dates"] = sorted({_fmt_date(day) for day, _ in reduces} | ({mark["reduce_date"]} if mark["reduce_date"] else set()))
        last_day, last_amount = max(reduces, key=lambda x: x[0])
        if not mark["reduce_date"] or _fmt_date(last_day) > mark["reduce_date"]:
            mark["reduce_date"] = _fmt_date(last_day)
            mark["reduce_amount_text"] = _money_text(-float(last_amount))


def sheet_flow_marks_for_stock(stock_code: str, dates: List[str], branch_name: str = "") -> Dict[str, Any]:
    """K 線權證分點買賣標註（事件配對版，只讀 Google Sheet）。

    規則：
    - **有編號的一定是 A～E 事件**：事件買進日標編號，同一筆事件的出清日標「同一個編號」。
    - 不是事件出清的賣出（小幅減碼、零星賣出）只畫三角形、不給編號，避免看起來像事件出清。
    - 金額用每日賣出明細的當日賣出金額；買進用事件的單日累積買進金額。
    """
    kf = core()
    empty = {"mode": "flow", "source": "sheet", "events": []}
    if not dates:
        return empty
    if str(branch_name or "").strip() == "__NO_WEEKLY_BRANCH__":
        return empty
    code = kf._normalize_stock_name_code_key(stock_code)
    start, end = _parse_sheet_date(dates[0]), _parse_sheet_date(dates[-1])
    if start is None or end is None:
        return empty
    visible = {str(d) for d in dates}

    bundle = load_abcde_event_rows()
    events = bundle["events"]
    rows = events[(events["stock_code"] == code) & (events["event_date"] >= start) & (events["event_date"] <= end)].copy()

    targets: List[str] = []
    if branch_name:
        for raw in [x for x in re.split(r"[,，、]", str(branch_name)) if x.strip()]:
            canonical, _ = resolve_branch(raw)
            if canonical:
                targets.append(canonical)
            else:
                normalized = kf.normalize_branch_name(raw)
                if normalized:
                    targets.append(normalized)
        targets = list(dict.fromkeys(targets))
        if targets:
            rows = rows[rows["branch"].isin(targets)]

    sells = _sell_rows(code)
    sell_amounts: Dict[Tuple[str, pd.Timestamp], float] = {}
    event_sales: Dict[Tuple[str, pd.Timestamp, pd.Timestamp], float] = {}
    if not sells.empty:
        sells = sells[(sells["_date"] >= start) & (sells["_date"] <= end)]
        if targets:
            sells = sells[sells["_branch"].isin(targets)]
        for _, row in sells.iterrows():
            key = (str(row["_branch"]), pd.Timestamp(row["_date"]).normalize())
            sell_amounts[key] = sell_amounts.get(key, 0.0) + float(row.get("_amount") or 0.0)
            event_day = _parse_sheet_date(row.get("事件日"))
            if event_day is not None and not pd.isna(event_day):
                event_day = pd.Timestamp(event_day).normalize()
                if event_day <= key[1]:
                    own_key = (key[0], event_day, key[1])
                    event_sales[own_key] = event_sales.get(own_key, 0.0) + float(row.get("_amount") or 0.0)

    def in_chart(day: Any) -> str:
        """回傳圖上對應的日期字串；不在這 70 根 K 棒內就回空字串。"""
        if day is None or pd.isna(day):
            return ""
        text = _fmt_date(day)
        return text if text in visible else ""

    flow_cover_start, _, _ = sell_detail_coverage()
    marks: List[Dict[str, Any]] = []
    claimed_amounts: Dict[Tuple[str, pd.Timestamp], float] = {}
    processed_actions: set = set()
    unverified: List[str] = []
    exit_groups: Dict[Tuple[str, pd.Timestamp], Dict[str, Any]] = {}
    ordered = list(rows.sort_values(["event_date", "branch"]).itertuples())
    event_numbers: Dict[Tuple[str, pd.Timestamp], List[int]] = {}
    for number, event in enumerate(ordered, 1):
        key = (str(event.branch), pd.Timestamp(event.event_date).normalize())
        event_numbers.setdefault(key, []).append(number)
    # A～E 事件的買進一律給編號；同一筆事件的出清沿用同一個編號。
    for no, row in enumerate(ordered, 1):
        branch = str(row.branch)
        event_day = pd.Timestamp(row.event_date).normalize()
        event_code = str(getattr(row, "event_code", "") or "")
        buy_day = in_chart(row.event_date)
        if buy_day:
            amount = float(getattr(row, "buy_amount", 0.0) or 0.0)
            marks.append({"no": no, "branch": branch, "event_codes": event_code, "kind": "event_buy",
                          "action": "buy", "action_text": "事件買進", "action_date": buy_day,
                          "net_amount": _num(amount, 0), "net_amount_text": _money_text(amount)})
        exit_date = getattr(row, "exit_date", None)
        exit_day = in_chart(exit_date)
        if exit_day:
            key = (branch, pd.Timestamp(exit_date).normalize())
            own_key = (branch, event_day, key[1])
            own_exit = _amount_or_zero(getattr(row, "exit_amount", None))
            amount = event_sales.get(own_key, 0.0) or own_exit
            # 出清要「兩張表都對得上」：A～E 事件表有出清日，每日賣出明細也真的有當天的賣出。
            # 例外是出清日早於賣出明細的涵蓋範圍（那張表只保留近期資料），這種情況依事件表標示。
            if amount <= 0:
                if flow_cover_start is None or pd.Timestamp(exit_date).normalize() >= flow_cover_start:
                    unverified.append(f"{branch} {exit_day}")
                    continue
            # 同日出清可合併圖示，但金額依原始事件核對，不混入其他事件的減碼。
            group = exit_groups.setdefault(key, {"nos": [], "codes": [], "day": exit_day, "amount": 0.0})
            action_key = (branch, event_day, key[1], "exit")
            if action_key not in processed_actions:
                processed_actions.add(action_key)
                group["amount"] += amount
                claimed_amounts[key] = claimed_amounts.get(key, 0.0) + amount
            group["nos"].append(no)
            if event_code and event_code not in group["codes"]:
                group["codes"].append(event_code)
        # 每日賣出明細的「事件日」對應原始買進；保留後續每一次減碼。
        reductions = {day: amount for (b, bought, day), amount in event_sales.items()
                      if b == branch and bought == event_day and in_chart(day) != exit_day}
        reduce_date = getattr(row, "reduce_date", None)
        reduce_day = in_chart(reduce_date)
        if reduce_day and reduce_day != exit_day:
            day = pd.Timestamp(reduce_date).normalize()
            own_amount = _amount_or_zero(getattr(row, "reduce_amount", None))
            # 明細窗口不足時只使用這筆事件本身的減碼金額，不借整個分點的日合計。
            if day not in reductions and own_amount > 0:
                reductions[day] = own_amount
        for day, amount in sorted(reductions.items()):
            day_text = in_chart(day)
            if not day_text or day < event_day or (exit_date is not None and not pd.isna(exit_date)
                                                  and day >= pd.Timestamp(exit_date).normalize()):
                continue
            action_key = (branch, event_day, day, "reduce")
            if action_key in processed_actions:
                continue
            processed_actions.add(action_key)
            key = (branch, day)
            claimed_amounts[key] = claimed_amounts.get(key, 0.0) + amount
            # 圖上減碼維持綠色 ▼；表格用來源編號連回買進，不能被當成出清。
            if amount >= MIN_SELL_MARK_AMOUNT:
                linked = event_numbers[(branch, event_day)]
                marks.append({"no": "", "branch": branch, "event_codes": event_code, "kind": "reduce",
                              "action": "sell", "action_text": "減碼", "action_date": day_text,
                              "source_event_no": linked[0], "source_event_nos": linked,
                              "source_event_date": _fmt_date(event_day),
                              "source_warrants": str(getattr(row, "warrant_list", "") or ""),
                              "net_amount": _num(-amount, 0), "net_amount_text": _money_text(-amount)})

    # 出清標記：一個分點、同一天只畫一個 ▼，編號＝當天被清掉的那幾筆買進的號碼。
    for (branch, _day), group in exit_groups.items():
        nos = sorted(group["nos"])
        label = "、".join(str(n) for n in nos[:3]) + (f"…共{len(nos)}筆" if len(nos) > 3 else "")
        amount = float(group["amount"] or 0.0)
        marks.append({"no": label, "no_list": nos, "branch": branch, "event_codes": "＋".join(group["codes"]),
                      "kind": "event_exit", "action": "sell", "action_text": "事件出清",
                      "action_date": group["day"], "net_amount": _num(-amount, 0),
                      "net_amount_text": _money_text(-amount)})

    # 10-26：對應不到任何事件的賣出（賣的是沒進事件表的部位，例如分次小額買進）不畫、不列表，只寫 Log，
    # 圖表專注在 A～E 事件部位。
    known_branches = {str(b) for b in rows["branch"].unique()} if not rows.empty else set()
    for (branch, day), amount in sorted(sell_amounts.items(), key=lambda item: -item[1]):
        amount = max(0.0, amount - claimed_amounts.get((branch, day), 0.0))
        if amount < MIN_SELL_MARK_AMOUNT:
            continue
        if targets and branch not in targets:
            continue
        if not targets and branch not in known_branches:
            continue
        day_text = in_chart(day)
        if not day_text:
            continue
        print(f"ℹ️ {code} 權證標註｜{branch} {day_text} 賣出 {_money_text(-amount)} 對應不到事件（非事件部位），圖表不顯示",
              flush=True)

    if not marks:
        print(f"ℹ️ {code} Google Sheet 權證標註：指定分點/期間無事件", flush=True)
        return empty

    if not targets:
        # 沒指定分點時只留累積金額最大的幾個分點，避免圖面過度擁擠。
        topn = max(1, _env_int("CHART_FLOW_TOP_BRANCHES", 4))
        totals: Dict[str, float] = {}
        for mark in marks:
            totals[mark["branch"]] = totals.get(mark["branch"], 0.0) + abs(float(mark.get("net_amount") or 0.0))
        keep = {name for name, _ in sorted(totals.items(), key=lambda item: -item[1])[:topn]}
        marks = [m for m in marks if m["branch"] in keep]

    max_marks = max(1, _env_int("CHART_FLOW_MAX_MARKS", 14))
    if len(marks) > max_marks:
        # 超量時先砍沒有編號的零星賣出，事件買賣一定保留。
        numbered = [m for m in marks if m["no"] != ""]
        extras = [m for m in marks if m["no"] == ""]
        extras.sort(key=lambda m: -abs(float(m.get("net_amount") or 0.0)))
        marks = numbered[:max_marks] + extras[: max(0, max_marks - len(numbered))]
    marks.sort(key=lambda m: (m["action_date"], str(m["no"])))
    if unverified:
        print(f"⚠️ {code} 出清日在賣出明細涵蓋範圍內、卻沒有對應賣出，圖上不標：{'、'.join(unverified[:6])}", flush=True)
    print(f"✅ {code} Google Sheet 權證標註｜branches={targets or 'auto'}｜"
          f"事件買進 {sum(1 for m in marks if m['kind'] == 'event_buy')} 個｜"
          f"已核對出清 {sum(1 for m in marks if m['kind'] == 'event_exit')} 個｜"
          f"減碼／零星賣出 {sum(1 for m in marks if m['kind'] == 'reduce')} 個", flush=True)
    return {"mode": "flow", "source": "sheet", "events": marks,
            "data_latest_event_date": _fmt_date(bundle.get("latest_event_date"))}


def moneydj_flow_marks_for_stock(stock_code: str, dates: List[str], branch_name: str = "") -> Dict[str, Any]:
    """K 線用「實際權證流水」買賣超點位。

    與 A～E 事件回放分開：先以「分點 × 股票 × 日期」聚合 MoneyDJ 淨額，
    同日不同權證的一買一賣會先互抵，降低換倉造成的假雙訊號。
    未指定分點時，只取區間累積絕對淨額最大的前幾個分點，避免圖面過度擁擠。
    """
    kf = core()
    if not dates:
        return {"mode": "flow", "events": []}
    code = kf._normalize_stock_name_code_key(stock_code)
    start, end = _parse_sheet_date(dates[0]), _parse_sheet_date(dates[-1])
    lookback = min(max(1, len(dates)), _env_int("WARRANT_FLOW_MAX_DAYS", 60))
    try:
        bundle = _warrant_flow_frame(code, lookback)
        flow = bundle.get("flow")
    except Exception as exc:
        print(f"⚠️ {code} 權證流水標註取得失敗：{type(exc).__name__}: {exc}", flush=True)
        return {"mode": "flow", "events": []}
    if flow is None or flow.empty:
        print(f"ℹ️ {code} 權證流水標註：區間內無資料", flush=True)
        return {"mode": "flow", "events": []}
    rows = flow.copy()
    rows["Date"] = pd.to_datetime(rows["Date"], errors="coerce").dt.normalize()
    rows = rows[rows["Date"].notna() & (rows["Date"] >= start) & (rows["Date"] <= end)]
    if branch_name:
        # MoneyDJ 備援是處理 Sheet 名冊外分點，不能用 Sheet 的 fuzzy resolve；直接正規化後精確篩選。
        targets = [kf.normalize_branch_name(raw) for raw in re.split(r"[,，、]", str(branch_name)) if raw.strip()]
        targets = list(dict.fromkeys(x for x in targets if x))
        rows = rows[rows["branch"].isin(targets)]
    else:
        topn = max(1, _env_int("CHART_FLOW_TOP_BRANCHES", 4))
        totals = rows.groupby("branch")["net_amount"].sum().abs().sort_values(ascending=False)
        rows = rows[rows["branch"].isin(list(totals.head(topn).index))]
    if rows.empty:
        print(f"ℹ️ {code} 權證流水標註：指定分點／篩選後無資料", flush=True)
        return {"mode": "flow", "events": []}
    daily = rows.groupby(["branch", "Date"], as_index=False)["net_amount"].sum()
    min_abs = max(0.0, _env_float("CHART_FLOW_MIN_ABS_AMOUNT", 100_000.0))
    daily = daily[daily["net_amount"].abs() >= min_abs]
    if daily.empty:
        print(f"ℹ️ {code} 權證流水標註：全部低於顯示門檻 {min_abs:g}", flush=True)
        return {"mode": "flow", "events": []}
    max_marks = max(1, _env_int("CHART_FLOW_MAX_MARKS", 14))
    # 優先保留大額點位；最後再依日期排序，圖面閱讀較自然。
    daily = daily.assign(_abs=daily["net_amount"].abs()).nlargest(max_marks, "_abs").sort_values("Date")
    marks = []
    for no, (_, row) in enumerate(daily.iterrows(), 1):
        amount = float(row["net_amount"])
        marks.append({
            "no": no,
            "branch": row["branch"],
            "action": "buy" if amount > 0 else "sell",
            "action_text": "買超" if amount > 0 else "賣超",
            "action_date": _fmt_date(row["Date"]),
            "net_amount": _num(amount, 0),
            "net_amount_text": _money_text(amount),
        })
    return {"mode": "flow", "events": marks}



def chart_flow_marks_for_stock(
    stock_code: str,
    dates: List[str],
    branch_name: str = "",
    *,
    source: str = "sheet",
    allow_moneydj_fallback: bool = False,
) -> Dict[str, Any]:
    """權證買賣點位入口。一般會員/週精選固定 Sheet；MoneyDJ 只給管理員明確備援。"""
    requested = str(source or "sheet").lower()
    if requested == "moneydj":
        result = moneydj_flow_marks_for_stock(stock_code, dates, branch_name)
        result["source"] = "moneydj_admin_fallback"
        return result
    result = sheet_flow_marks_for_stock(stock_code, dates, branch_name)
    if result.get("events") or not allow_moneydj_fallback:
        return result
    print(f"⚠️ {stock_code} Sheet 無權證標註，管理員備援改用 MoneyDJ｜branch={branch_name}", flush=True)
    fallback = moneydj_flow_marks_for_stock(stock_code, dates, branch_name)
    fallback["source"] = "moneydj_admin_fallback"
    return fallback


# ============================================================
# 持股成本位置（型態／操作類問題用；只整理價位，不下買賣指令）
# ============================================================

NEAR_ZONE_RATIO = _env_float("NEAR_VOLUME_ZONE_RATIO", 0.5)


def key_price_levels(tech: Dict[str, Any], vp: Dict[str, Any]) -> Dict[str, Any]:
    """現價上下方的關鍵價位（均線、附近大量區、布林三軌），附距現價 %；全部來自既有計算結果。

    關鍵價位要保留大量區，但版面也要精簡，因此：
    1. 大量區太遠（預設超過 12%）就省略。
    2. 若股價在大量區上方，只保留該大量區「上緣」作為支撐參考。
    3. 若股價在大量區下方，只保留該大量區「下緣」作為壓力參考。
    4. 只有當股價落在大量區內時，才同時保留上下緣。
    5. 量區若符合條件，即使不在最近幾個均線價位內，也會額外保留。
    """
    close = _num(tech.get("close"))
    levels: List[Dict[str, Any]] = []
    zone_keep_pct = max(0.0, float(_env_float("KEY_LEVEL_ZONE_MAX_DISTANCE_PCT", 12.0)))

    def add(label: str, value: Any, source: str) -> None:
        price = _num(value)
        if price is not None and price > 0:
            levels.append({"label": label, "price": price, "source": source})

    def add_zone(label: str, low: Any, high: Any) -> None:
        low_p = _num(low)
        high_p = _num(high)
        if low_p is None or high_p is None or low_p <= 0 or high_p <= 0:
            return
        # 沒有 close 時保守保留兩端；有 close 時依相對位置精簡。
        if close is None:
            add(f"{label}下緣", low_p, "volume_zone")
            add(f"{label}上緣", high_p, "volume_zone")
        elif close > high_p:
            add(f"{label}上緣", high_p, "volume_zone")
        elif close < low_p:
            add(f"{label}下緣", low_p, "volume_zone")
        else:
            add(f"{label}下緣", low_p, "volume_zone")
            add(f"{label}上緣", high_p, "volume_zone")

    for key, info in (tech.get("moving_averages") or {}).items():
        add(key, (info or {}).get("value"), "ma")
    for key, label in (("maximum_volume_zone", "最大量區"), ("second_volume_zone", "第二大量區")):
        zone = vp.get(key) or {}
        add_zone(label, zone.get("price_low"), zone.get("price_high"))
    for zone in vp.get("near_volume_zones") or []:      # 10-06：前兩大以外、靠近收盤的大量區（聯電 09 月初整理區）
        add_zone("近價大量區", zone.get("price_low"), zone.get("price_high"))
    bb = tech.get("bollinger") or {}
    add("布林上軌", bb.get("upper"), "bollinger")
    add("布林下軌", bb.get("lower"), "bollinger")  # 布林中軌就是 MA20，不重複列

    if close is not None:
        for lv in levels:
            lv["distance_from_close_pct"] = _pct(lv["price"], close)

    def _keep_volume_zone(lv: Dict[str, Any]) -> bool:
        if lv.get("source") != "volume_zone":
            return True
        dist = lv.get("distance_from_close_pct")
        return dist is not None and abs(float(dist)) <= zone_keep_pct

    def _finalize(items: List[Dict[str, Any]], *, support: bool, base_limit: int) -> List[Dict[str, Any]]:
        ordered = sorted(items, key=(lambda lv: -lv["price"]) if support else (lambda lv: lv["price"]))
        base = list(ordered[:base_limit])
        seen = {(str(lv.get("label")), float(lv.get("price"))) for lv in base}
        extras = []
        for lv in ordered[base_limit:]:
            key = (str(lv.get("label")), float(lv.get("price")))
            if lv.get("source") == "volume_zone" and key not in seen:
                extras.append(lv)
                seen.add(key)
        return base + extras

    supports_pool = [lv for lv in levels if close is not None and lv["price"] <= close and _keep_volume_zone(lv)]
    resistances_pool = [lv for lv in levels if close is not None and lv["price"] > close and _keep_volume_zone(lv)]
    supports = _finalize(supports_pool, support=True, base_limit=3)
    resistances = _finalize(resistances_pool, support=False, base_limit=2)
    return {"close": close, "levels": levels, "supports": supports, "resistances": resistances,
            "zone_keep_pct": zone_keep_pct}


def get_cost_position_context(stock_code: str, cost_price: float) -> Dict[str, Any]:
    """成本價相對現價、均線、大量區、布林的位置，以及現價上下方的關鍵價位（全部 Python 計算）。"""
    code, name = _stock_identity(stock_code)
    cost = float(cost_price)
    if cost <= 0:
        raise ToolDataError("成本價必須大於 0")
    tech = get_technical_analysis(code)
    vp = get_volume_profile(code)
    key_levels = key_price_levels(tech, vp)
    close, levels = key_levels["close"], key_levels["levels"]

    def relation(price: float) -> str:
        return "高於" if cost > price else "低於" if cost < price else "等於"

    supports, resistances = key_levels["supports"], key_levels["resistances"]
    return {
        "stock_code": code,
        "stock_name": name,
        "data_date": tech.get("data_date"),
        "cost_price": _num(cost),
        "close": close,
        "unrealized_pct": _pct(close, cost),
        "cost_vs_levels": [{"label": lv["label"], "price": lv["price"], "cost_is": relation(lv["price"])} for lv in levels],
        "pattern_label": vp.get("pattern_label"),
        "ma_alignment": tech.get("ma_alignment"),
        "supports_below_close": supports,
        "resistances_above_close": resistances,
        "note": "價位全部來自日K收盤計算的均線、大量區與布林；僅供觀察，不是買賣指令或目標價",
    }


# ============================================================
# Tool 註冊表
# ============================================================

def get_chart_panel(stock_code: str, branch_name: str = "", with_marks: bool = True, mark_mode: str = "event", flow_source: str = "sheet", allow_moneydj_fallback: bool = False, lookback: int = 0) -> Dict[str, Any]:
    """Only Python OHLC data enters the chart; never parse prices from AI text."""
    kf = core()
    futures = str(stock_code or "").strip().upper() in FUTURES_CODES
    code = str(stock_code).strip().upper() if futures else kf._normalize_stock_name_code_key(stock_code)
    bundle = _load_price_bundle(code)
    df = bundle["df"].copy().sort_index()
    df = df[~df.index.duplicated(keep="last")]
    required = ["Open", "High", "Low", "Close"]
    chart_columns = required + ["Volume", "MV5", "MV20", "MA5", "MA10", "MA20", "MA60", "BB_UPPER", "BB_MID", "BB_LOWER"]
    for column in chart_columns:
        if column in df:
            df[column] = pd.to_numeric(df[column], errors="coerce").replace([float("inf"), -float("inf")], float("nan"))
    df = df.dropna(subset=required)
    valid = ((df["High"] >= df[["Open", "Close", "Low"]].max(axis=1)) &
             (df["Low"] <= df[["Open", "Close", "High"]].min(axis=1)))
    if not valid.all():   # 不合理的 K 棒以前是無聲刪除，缺一根圖上看不出來
        print(f"⚠️ {code} 有 {int((~valid).sum())} 根 K 棒數值不合理已排除："
              f"{'、'.join(_fmt_date(d) for d in df.index[~valid][-5:])}", flush=True)
    df = df[valid]
    if df.empty:
        raise ToolDataError("沒有有效的 OHLC 資料")
    # Same window as the reference report (70 by default)；覆盤筆記會傳 lookback 讓買進日落在圖內。
    plot_df = df.tail(max(1, int(lookback or getattr(kf, "CHART_LOOKBACK", 70))))
    bars = []
    for date, row in plot_df.iterrows():
        bars.append({"date": _fmt_date(date), **{
            key: _num(row.get(key), 6) for key in chart_columns
        }})
    try:
        name = FUTURES_CODES[code] if futures else resolve_stock_name(code)
    except Exception:
        name = ""
    previous = df["Close"].iloc[-2] if len(df) > 1 else None
    profile = {}
    try:
        # Same 20% lower wick / 60% body / 20% upper wick allocation as the
        # reference report. Keep every bin and the original ranking indices.
        closed_plot = closed_frame(bundle).tail(len(plot_df) - (1 if bundle.get("intraday") else 0))
        stats = kf._calculate_weighted_volume_profile_stats(closed_plot if not closed_plot.empty else plot_df, n_bins=40)
        if stats:
            profile = {
                "bins": [float(v) for v in stats["bins"]],
                "profile": [float(v) for v in stats["profile"]],
                "max_idx": int(stats["max_idx"]),
                "second_idx": int(stats["second_idx"]),
            }
    except Exception as exc:
        print(f"⚠️ {code} 價量分布取得失敗：{err_text(exc)}", flush=True)
    marks: Dict[str, Any] = {}
    if with_marks:
        try:
            marks = (chart_flow_marks_for_stock(code, [bar["date"] for bar in bars], branch_name, source=flow_source, allow_moneydj_fallback=allow_moneydj_fallback) if str(mark_mode).lower() == "flow" else chart_marks_for_stock(code, [bar["date"] for bar in bars], branch_name))
        except Exception as exc:  # Sheet 失敗時 K 線照畫，只是沒有分點標註
            print(f"⚠️ {code} 分點買賣標註略過：{type(exc).__name__}: {exc}", flush=True)
            marks = {"mode": str(mark_mode).lower(), "events": []}
    return {"stock_code": code, "stock_name": name, "bars": bars,
            "volume_profile": profile, "marks": marks, "intraday": bundle.get("intraday") or {},
            "price_basis_note": price_source_note(bundle),
            "bollinger": analyze_bollinger(closed_frame(bundle)),
            "change_pct": float((df["Close"].iloc[-1] / previous - 1) * 100) if previous else None,
            **({"volume_unit": "口"} if futures else {})}



# ============================================================
# 市場廣度：指數是不是只靠權值股撐住
# ============================================================

# 市值前段的權值股（等權平均，只用來對照「權值股 vs 其他股票」，不是指數權重計算）。
HEAVYWEIGHT_LIMIT = max(3, _env_int("DISCORD_AI_HEAVYWEIGHT_LIMIT", 8))   # 盤中最多抓幾檔權值股
# 報價慢的時候不要拖住整題：抓到幾檔算幾檔，剩下的用已取得的樣本計算。
HEAVYWEIGHT_BUDGET_SECONDS = max(2.0, _env_float("DISCORD_AI_HEAVYWEIGHT_BUDGET", 6.0))
HEAVYWEIGHT_CODES = [c.strip() for c in os.getenv(
    "DISCORD_AI_HEAVYWEIGHTS", "2330,2317,2454,2308,2382,2881,2882,2891,3711,2303,1216,2412").split(",") if c.strip()]


def _mis_quotes(channels: List[str]) -> List[Dict[str, Any]]:
    """證交所 MIS 批次報價：一個請求可以同時要指數與個股，回傳 [{key, name, change_pct, time}]。"""
    if not stock_live_quotes() or not channels:
        return []
    started = time.perf_counter()
    status = 0
    try:
        session = core().get_thread_session()
        # 個股報價要帶時間戳，否則 MIS 只會回指數、個股那幾筆會整批消失。
        response = session.get(MIS_INDEX_URL,
                               params={"ex_ch": "|".join(channels), "json": "1", "delay": "0",
                                       "_": str(int(time.time() * 1000))},
                               headers=MIS_INDEX_HEADERS, timeout=(4, 8))
        status = int(response.status_code)
        response.raise_for_status()
        payload = response.json() or {}
    finally:
        record_api_event("TWSE-MIS", status=status, latency=time.perf_counter() - started)
    rows = []
    for item in payload.get("msgArray") or []:
        if not mis_item_is_today(item):
            continue   # 昨天的報價不可當今天盤中
        try:
            close = float(item.get("z") or item.get("o") or 0)
            previous = float(item.get("y") or 0)
        except (TypeError, ValueError):
            continue
        if close <= 0 or previous <= 0:
            continue
        rows.append({"key": str(item.get("ch") or "").split(".")[0], "name": str(item.get("n") or ""),
                     "change_pct": round((close / previous - 1) * 100, 2), "close": close,
                     "time": str(item.get("t") or "")[:5]})
    return rows


def _heavyweight_quotes(codes: List[str]) -> Dict[str, Dict[str, Any]]:
    try:
        import yahoo_quotes
        return yahoo_quotes.prime(codes, HEAVYWEIGHT_BUDGET_SECONDS)     # 11-03：直接用 prime 回傳的，重讀可能剛好過期
    except Exception as exc:
        print(f"⚠️ 盤面廣度：權值股批次報價失敗，改逐檔｜{err_text(exc)}", flush=True)
        return {}


def _breadth_verdict(data: Dict[str, Any]) -> str:
    """回答「是不是只有權值股在動」：先比權值股 vs 其他股票，抓不到權值股時退回加權 vs 櫃買。"""
    heavy = data.get("heavyweight_median_pct")
    others = data.get("others_change_pct")
    taiex, tpex = data.get("taiex_change_pct"), data.get("tpex_change_pct")
    ratio = data.get("advance_ratio_pct")
    label = "其他股票"
    if heavy is None:
        heavy, others, label = taiex, tpex, "櫃買指數"
        if heavy is None or others is None:
            return "資料不足，無法判斷是不是權值股單獨表現"
    if others is None:
        return "只取得權值股報價，沒有可比較的對照組"
    gap = float(heavy) - float(others)
    wide = ratio is not None and ratio >= 55
    narrow = ratio is not None and ratio < 45
    if gap >= 0.5 and (narrow or not wide):
        return f"權值股明顯強過{label}（差距 {gap:+.2f} 個百分點），指數主要靠權值股撐住"
    if gap >= 0.5:
        return f"權值股較強（比{label}多 {gap:+.2f} 個百分點），但上漲類股仍過半，不是只有權值股在漲"
    if gap <= -0.5:
        return f"權值股反而弱於{label}（差距 {gap:+.2f} 個百分點），資金偏向中小型股"
    return f"權值股和{label}表現接近（差距 {gap:+.2f} 個百分點），盤面沒有明顯偏食"


def get_market_breadth() -> Dict[str, Any]:
    """盤面廣度：權值股 vs 其他股票，用來回答「是不是只有權值股在動」。

    盤中：證交所 MIS 一個請求同時取加權、櫃買、權值股與類股指數（不佔富果額度）。
    非盤中：本地日K底庫算全市場個股（0 個請求），廣度用真正的上漲家數。
    """
    now = taipei_now()
    minutes = now.hour * 60 + now.minute
    session = now.weekday() < 5 and 9 * 60 <= minutes <= 13 * 60 + 35
    # 收盤後本地底庫通常還沒有今天的日K，直接拿會變成昨天的漲跌；
    # 交易日 09:00～20:00 一律用即時報價（收盤後取到的就是今天的收盤價）。
    live = stock_live_quotes() and now.weekday() < 5 and 9 * 60 <= minutes <= 20 * 60
    today = _fmt_date(now)
    result: Dict[str, Any] = {}
    if live:
        sectors: List[Dict[str, Any]] = []
        benchmarks: Dict[str, float] = {}
        stamp = ""
        try:
            # 指數（加權、櫃買、類股）走 MIS：一個請求、穩定、免金鑰。
            rows = _mis_quotes(["tse_t00.tw", "otc_o00.tw"] + [f"tse_t{i:02d}.tw" for i in range(1, 32)])
            for row in rows:
                stamp = row.get("time") or stamp
                label = str(row.get("name") or "").replace("類指數", "").replace("指數", "")
                if row["key"] == "t00":
                    benchmarks["加權"] = row["change_pct"]
                elif row["key"] == "o00":
                    benchmarks["櫃買"] = row["change_pct"]
                elif label not in ("其他", "其他電子", "電子工業"):
                    sectors.append({"name": label, "change_pct": row["change_pct"]})
        except Exception as exc:
            print(f"⚠️ 盤面廣度取指數失敗：{err_text(exc)}", flush=True)
        # 11-02 Log（測試版 11-03 移植）：逐檔載入整份個股資料，6 秒只拿到 1 檔。改成奇摩一個請求整批抓，奇摩沒回的才逐檔補。
        heavy: List[Dict[str, Any]] = []
        heavy_codes = HEAVYWEIGHT_CODES[:HEAVYWEIGHT_LIMIT]
        quotes = _heavyweight_quotes(heavy_codes)
        deadline = time.monotonic() + HEAVYWEIGHT_BUDGET_SECONDS
        out_of_time = False
        for code in heavy_codes:
            quote = quotes.get(code)
            if quote:
                heavy.append({"name": quote.get("name") or code, "code": code,
                              "change_pct": round(float(quote["change_pct"]), 2), "close": _num(quote.get("price"))})
                continue
            if out_of_time or time.monotonic() >= deadline:
                out_of_time = True
                continue
            try:
                overview = get_stock_overview(code)
            except Exception:
                continue
            if overview.get("data_date", today) != today:
                continue      # 平日休市（國定假日、颱風假）或報價中斷：這是前一個交易日的收盤，不能當成今天的
            pct = _num(overview.get("change_pct"))
            if pct is None:
                continue
            heavy.append({"name": overview.get("stock_name") or code, "code": code,
                          "change_pct": round(pct, 2), "close": _num(overview.get("close"))})
        if out_of_time:
            print(f"⚠️ 盤面廣度：權值股報價已達 {HEAVYWEIGHT_BUDGET_SECONDS:.0f} 秒上限，"
                  f"改用已取得的 {len(heavy)} 檔", flush=True)
        if heavy or benchmarks:
            heavy_values = sorted(r["change_pct"] for r in heavy)
            heavy_sorted = sorted(heavy, key=lambda r: -r["change_pct"])
            sector_values = sorted(r["change_pct"] for r in sectors)
            advancing = sum(1 for v in sector_values if v > 0)
            result = {
                "basis": "盤中即時" if session else "今日收盤", "time": stamp,
                "taiex_change_pct": benchmarks.get("加權"), "tpex_change_pct": benchmarks.get("櫃買"),
                "heavyweight_sample": len(heavy),
                "heavyweight_median_pct": round(heavy_values[len(heavy_values) // 2], 2) if heavy_values else None,
                "heavyweights": heavy_sorted,
                "heavyweight_top": heavy_sorted[:3],
                "heavyweight_bottom": heavy_sorted[-3:] if len(heavy_sorted) > 3 else [],
                "others_label": "櫃買指數（中小型股為主）", "others_change_pct": benchmarks.get("櫃買"),
                "sector_sample": len(sectors),
                "sector_median_pct": round(sector_values[len(sector_values) // 2], 2) if sector_values else None,
                "sector_advancing": advancing, "sector_total": len(sector_values),
                "advance_ratio_pct": round(advancing / len(sector_values) * 100, 1) if sector_values else None,
                "strongest": [{"name": r["name"], "change_pct": r["change_pct"]}
                              for r in sorted(sectors, key=lambda r: -r["change_pct"])[:3]],
                "weakest": [{"name": r["name"], "change_pct": r["change_pct"]}
                            for r in sorted(sectors, key=lambda r: -r["change_pct"])[-3:]],
            }
    if not result:
        try:
            import local_market_cache
            codes = local_market_cache.codes_with_history(69)
            changes_map = local_market_cache.latest_changes(codes)
        except Exception as exc:
            raise ToolDataError("目前沒有可用的全市場漲跌資料") from exc
        pairs = [(code, float((info or {}).get("change_pct") or 0.0)) for code, info in changes_map.items()]
        if not pairs:
            raise ToolDataError("本地底庫沒有可用的全市場漲跌資料")
        heavy_pairs = [(c, v) for c, v in pairs if c in HEAVYWEIGHT_CODES]
        other_values = sorted(v for c, v in pairs if c not in HEAVYWEIGHT_CODES)
        heavy_values = sorted(v for _, v in heavy_pairs)
        advancing = sum(1 for v in other_values if v > 0)
        names = {}
        try:
            names = get_stock_name_map() or {}
        except Exception:
            names = {}
        heavy_sorted = sorted(heavy_pairs, key=lambda x: -x[1])
        result = {
            "basis": "收盤資料", "time": "",
            "data_date": max((str((info or {}).get("date") or "") for info in changes_map.values()), default=""),
            "taiex_change_pct": None, "tpex_change_pct": None,
            "heavyweight_sample": len(heavy_values),
            "heavyweight_median_pct": round(heavy_values[len(heavy_values) // 2], 2) if heavy_values else None,
            "heavyweights": [{"name": names.get(c, c), "code": c, "change_pct": round(v, 2),
                              "close": _num((changes_map.get(c) or {}).get("close"))} for c, v in heavy_sorted],
            "heavyweight_top": [{"name": names.get(c, c), "code": c, "change_pct": round(v, 2)}
                                for c, v in heavy_sorted[:3]],
            "heavyweight_bottom": [{"name": names.get(c, c), "code": c, "change_pct": round(v, 2)}
                                   for c, v in heavy_sorted[-3:]],
            "others_label": f"其餘 {len(other_values):,} 檔個股中位數",
            "others_change_pct": round(other_values[len(other_values) // 2], 2) if other_values else None,
            "sector_sample": 0, "sector_median_pct": None,
            "sector_advancing": advancing, "sector_total": len(other_values),
            "advance_ratio_pct": round(advancing / len(other_values) * 100, 1) if other_values else None,
            "strongest": [], "weakest": [],
        }
        for code in ("TAIEX", "TPEX"):
            try:
                frame = closed_frame(_load_price_bundle(code))
                if len(frame) >= 2:
                    pct = round(float(frame["Close"].iloc[-1] / frame["Close"].iloc[-2] - 1) * 100, 2)
                    result["taiex_change_pct" if code == "TAIEX" else "tpex_change_pct"] = pct
            except Exception:
                continue
    result["verdict"] = _breadth_verdict(result)
    result["definition_note"] = (
        "權值股＝市值前段的 " + str(len(HEAVYWEIGHT_CODES)) + " 檔（等權比較，非指數權重計算）；"
        "盤中以櫃買指數代表中小型股，收盤後改用全市場其餘個股的中位數與上漲家數")
    return result


def get_index_contribution(top: int = 0, market: str = "") -> Dict[str, Any]:
    """加權與櫃買的指數貢獻點數：誰把指數拉上去、誰把它拖下來（權重 × 漲跌）。market 指定就只算那個市場。
    11-03：/ace 管理員預覽列前 10（測試版 11-02 定案）；/ask 維持前 5，等下放時再一起改。"""
    import index_contribution
    preview = market_preview()     # 11-04：/ask 也用新版（前 10、股價欄、指數漲跌幅）
    out = index_contribution.report(top=max(3, int(top or (10 if preview else 5))), market=str(market or ""))
    for row in out.get("markets") or []:
        if preview:
            row["price_columns"] = True       # 圖卡用新版（股價、漲跌停底色），answer_image.contribution_card
        else:
            row.pop("index_change_pct", None)   # 11-04：指數漲跌幅先只給 /ace（圖卡、文字版、AI 都看不到）
    return out


# K 線圖大約 3 個月；三大法人柱狀圖要蓋滿整張 K 線，所以抓的天數比統計用的 20 日多。
INST_CHART_DAYS = 90


def get_institutional_flow(stock_code: str, days: int = 20) -> Dict[str, Any]:
    """個股三大法人買賣超（FinMind，單位：張）：最新一日、近5／近20日合計、連買連賣天數。GENERAL 可用，不是權證分點。"""
    code, name = _stock_identity(stock_code)
    kf = core()
    fetch = getattr(kf, "fetch_inst_60d_from_finmind_token", None)
    if fetch is None:
        raise ToolDataError("主程式沒有三大法人函式")
    started = time.perf_counter()
    try:
        frame = fetch(code, days=max(int(days or 20), INST_CHART_DAYS) + 10)
        record_api_event("FinMindData", status=200, latency=time.perf_counter() - started)
    except Exception as exc:
        record_api_event("FinMindData", status=500, latency=time.perf_counter() - started)
        raise ToolDataError(f"{code} 三大法人資料暫時無法取得：{type(exc).__name__}: {exc}") from exc
    if frame is None or frame.empty:
        raise ToolDataError(f"{code} 三大法人沒有資料")
    full = frame.copy()
    full["Date"] = pd.to_datetime(full["Date"]).dt.normalize()
    full = full.sort_values("Date")
    frame = full.tail(max(5, int(days or 20)))          # 統計：最新一日、近5／近20日、連買連賣
    chart = full.tail(INST_CHART_DAYS)                   # 圖：整段 K 線期間
    labels = (("foreign", "外資"), ("invest", "投信"), ("dealer", "自營商"))

    def streak(values: List[float]) -> int:
        """正數＝連買天數、負數＝連賣天數（從最新一天往回數）。"""
        count, sign = 0, 0
        for value in reversed(values):
            now = 1 if value > 0 else -1 if value < 0 else 0
            if now == 0 or (sign and now != sign):
                break
            sign, count = now, count + 1
        return count * sign

    investors = []
    for key, label in labels:
        values = [float(v or 0) for v in frame[key].tolist()]
        investors.append({
            "investor": label,
            "latest_lots": int(round(values[-1])),
            "sum_5d_lots": int(round(sum(values[-5:]))),
            "sum_20d_lots": int(round(sum(values[-20:]))),
            "streak_days": streak(values),
        })
    total = [float(sum(float(getattr(r, k) or 0) for k, _ in labels)) for r in frame.itertuples()]
    return {
        "stock_code": code, "stock_name": name, "unit": "張",
        "data_date": _fmt_date(frame["Date"].iloc[-1]),
        "investors": investors,
        "total_latest_lots": int(round(total[-1])), "total_5d_lots": int(round(sum(total[-5:]))),
        "rows": [{"date": _fmt_date(r.Date), "foreign": float(r.foreign), "invest": float(r.invest),
                  "dealer": float(r.dealer)} for r in chart.itertuples()],
        "definition_note": "三大法人為交易所公布的外資／投信／自營商買賣超，收盤後才更新；不是權證分點資料",
    }


_MARKET_INST_NAMES = {"Foreign_Investor": "foreign", "Foreign_Dealer_Self": "foreign", "Investment_Trust": "invest",
                      "Dealer_self": "dealer", "Dealer_Hedging": "dealer"}


def _streak(values: List[float]) -> int:
    """正數＝連買天數、負數＝連賣天數（從最新一天往回數）。"""
    count, sign = 0, 0
    for value in reversed(values):
        now = 1 if value > 0 else -1 if value < 0 else 0
        if now == 0 or (sign and now != sign):
            break
        sign, count = now, count + 1
    return count * sign


# 上櫃三大法人：TPEx 只提供「單日」彙總（一次一天），所以每天抓一次存本地 kv（tpex_inst:日期），
# 背景慢慢補齊近 90 個交易日；會員查詢時只補最近幾天。外資自營商已含在自營商合計裡（TPEx 註明），外資用「不含自營商」。
TPEX_INST_URL = "https://www.tpex.org.tw/www/zh-tw/insti/summary?type=Daily&date={date}&response=json"
_TPEX_INST_NAMES = {"外資及陸資(不含自營商)": "foreign", "投信": "invest", "自營商合計": "dealer"}
TPEX_INST_QUERY_FETCH = max(0, _env_int("DISCORD_AI_TPEX_INST_QUERY_FETCH", 5))     # 會員查詢時最多補幾天
_TPEX_INST_LOCK = threading.Lock()


def _tpex_inst_fetch(day: datetime) -> Optional[Dict[str, float]]:
    """抓一天（億元）；休市存 {}（之後不再抓）；今天還沒公布回 None（不存，之後再試）。"""
    kf = core()
    url = TPEX_INST_URL.format(date=day.strftime("%Y/%m/%d"))
    session = kf.get_thread_session()
    getter = getattr(kf, "_requests_get_with_aia_fallback", None)   # 海外連 TPEx 走 Cloudflare 缺中繼憑證：主程式依 AIA 補
    started = time.perf_counter()
    try:
        kwargs = {"headers": {"User-Agent": "Mozilla/5.0 AceAI/1.0"}, "timeout": (4, 12)}
        response = getter(session, url, **kwargs) if getter else session.get(url, **kwargs)
        response.raise_for_status()
        payload = response.json()
        record_api_event("TPEx", status=200, latency=time.perf_counter() - started)
    except Exception:
        record_api_event("TPEx", status=500, latency=time.perf_counter() - started)
        raise
    rows = ((payload.get("tables") or [{}])[0] or {}).get("data") or []
    out: Dict[str, float] = {}
    for row in rows:
        key = _TPEX_INST_NAMES.get(str(row[0] if row else "").strip("　 \t"))
        if key and len(row) >= 4:
            out[key] = round(float(str(row[3]).replace(",", "") or 0) / 1e8, 2)
    day_key = f"tpex_inst:{day.strftime('%Y-%m-%d')}"
    if len(out) == 3:
        local_market_cache.set_state(day_key, out)
        return out
    if day.date() < taipei_now().date():
        local_market_cache.set_state(day_key, {})          # 過去的日子沒資料＝休市，記下來不再抓
    return None


def _tpex_candidate_days(count: int) -> List[datetime]:
    """近 count 個交易日的候選（平日，新到舊，多抓一些以涵蓋休市）。"""
    day = taipei_now().replace(hour=0, minute=0, second=0, microsecond=0)
    out: List[datetime] = []
    while len(out) < int(count * 1.35) + 10:
        if day.weekday() < 5:
            out.append(day)
        day -= timedelta(days=1)
    return out


def sync_tpex_institutional(max_requests: int = 30, days: int = INST_CHART_DAYS,
                            log: Optional[Callable[[str], None]] = None) -> int:
    """背景補上櫃法人歷史（新到舊，每輪最多 max_requests 次）；回傳這輪抓了幾天。"""
    fetched, errors = 0, 0
    if not _TPEX_INST_LOCK.acquire(blocking=False):
        return 0
    try:
        for day in _tpex_candidate_days(days):
            if fetched >= max_requests:
                break
            if local_market_cache.get_state(f"tpex_inst:{day.strftime('%Y-%m-%d')}") is not None:
                continue
            if day.date() == taipei_now().date() and taipei_now().hour < 15:
                continue                                    # 今天收盤後才公布
            try:
                _tpex_inst_fetch(day)
            except Exception as exc:
                errors += 1
                if log:
                    log(f"上櫃三大法人補資料失敗｜{day:%Y-%m-%d}｜{type(exc).__name__}: {exc}")
                if errors >= 3:
                    break                                   # 連續出錯：來源有問題，這輪先停
                continue
            fetched += 1
            time.sleep(0.3)
    finally:
        _TPEX_INST_LOCK.release()
    if (fetched or errors) and log:
        log(f"上櫃三大法人｜已有 {tpex_inst_days_available(days)}/{days} 個交易日｜本輪補 {fetched} 天｜失敗 {errors}")
    return fetched


TPEX_INST_KICK = threading.Event()        # 會員查到缺資料時叫醒背景補資料執行緒


def tpex_inst_days_available(days: int = INST_CHART_DAYS) -> int:
    count = 0
    for day in _tpex_candidate_days(days):
        if local_market_cache.get_state(f"tpex_inst:{day.strftime('%Y-%m-%d')}"):
            count += 1
    return min(count, days)


def _tpex_inst_daily(days: int) -> Tuple[Dict[str, Dict[str, float]], int]:
    """讀本地上櫃法人（最近幾天沒有就當場補，最多 TPEX_INST_QUERY_FETCH 次）；回傳 ({日期: 值}, 還沒補到的天數)。"""
    daily: Dict[str, Dict[str, float]] = {}
    missing, budget = 0, TPEX_INST_QUERY_FETCH
    for day in _tpex_candidate_days(days):
        key = day.strftime("%Y-%m-%d")
        value = local_market_cache.get_state(f"tpex_inst:{key}")
        if value is None and budget > 0 and not (day.date() == taipei_now().date() and taipei_now().hour < 15):
            budget -= 1
            try:
                value = _tpex_inst_fetch(day)
            except Exception:
                budget = 0                                  # 來源失敗：不再逐天重試，用已有的資料
        if value is None:
            missing += 1
        elif value:
            daily[key] = value
        if len(daily) >= days:
            break
    if missing:
        TPEX_INST_KICK.set()
    return daily, missing


def get_market_institutional(days: int = INST_CHART_DAYS, market: str = "twse") -> Dict[str, Any]:
    """全市場三大法人買賣超金額（單位：億元）。market="twse" 上市：FinMind TaiwanStockTotalInstitutionalInvestors
    （外資＝外資及陸資＋外資自營商；自營商＝自行買賣＋避險）；market="tpex" 上櫃：TPEx 每日彙總（本地累積）。收盤後才更新。"""
    if str(market).lower() == "tpex":
        daily, missing = _tpex_inst_daily(max(5, int(days or 20)))
        if not daily:
            raise ToolDataError("上櫃三大法人資料暫時無法取得")
        return _market_inst_summary(daily, max(5, int(days or 20)), "上櫃", missing)
    kf = core()
    end = taipei_now()
    start = end - timedelta(days=max(10, int(days or 20)) * 2 + 10)
    started = time.perf_counter()
    try:
        raw = kf._finmind_get_data("TaiwanStockTotalInstitutionalInvestors", start_date=start.strftime("%Y-%m-%d"),
                                   end_date=end.strftime("%Y-%m-%d"), allow_empty=False)
        record_api_event("FinMindData", status=200, latency=time.perf_counter() - started)
    except Exception as exc:
        record_api_event("FinMindData", status=500, latency=time.perf_counter() - started)
        raise ToolDataError("全市場三大法人資料暫時無法取得") from exc
    if raw is None or raw.empty:
        raise ToolDataError("全市場三大法人沒有資料")
    daily: Dict[str, Dict[str, float]] = {}
    for row in raw.to_dict("records"):
        key = _MARKET_INST_NAMES.get(str(row.get("name") or ""))
        day = str(row.get("date") or "")[:10]
        if not key or not day:
            continue
        net = (float(row.get("buy") or 0) - float(row.get("sell") or 0)) / 1e8
        daily.setdefault(day, {"foreign": 0.0, "invest": 0.0, "dealer": 0.0})[key] += net
    if not daily:
        raise ToolDataError("全市場三大法人沒有有效日期")
    return _market_inst_summary(daily, max(5, int(days or 20)), "上市", 0)


def _market_inst_summary(daily: Dict[str, Dict[str, float]], days: int, scope: str, missing: int) -> Dict[str, Any]:
    dates = sorted(daily)[-days:]
    rows = [{"date": d.replace("-", "/"), **{k: round(v, 2) for k, v in daily[d].items()}} for d in dates]
    investors = []
    for key, label in (("foreign", "外資"), ("invest", "投信"), ("dealer", "自營商")):
        values = [r[key] for r in rows]
        investors.append({"investor": label, "latest_yi": round(values[-1], 2), "sum_5d_yi": round(sum(values[-5:]), 2),
                          "sum_20d_yi": round(sum(values[-20:]), 2), "streak_days": _streak(values)})
    total = [r["foreign"] + r["invest"] + r["dealer"] for r in rows]
    return {
        "market": "tpex" if scope == "上櫃" else "twse", "missing_days": missing,
        "scope": "上櫃" if scope == "上櫃" else "上市（集中市場）", "unit": "億元", "data_date": rows[-1]["date"], "investors": investors,
        "total_latest_yi": round(total[-1], 2), "total_5d_yi": round(sum(total[-5:]), 2),
        "total_20d_yi": round(sum(total[-20:]), 2), "total_streak_days": _streak(total), "rows": rows,
        "definition_note": f"交易所公布的{scope}三大法人買賣超金額（億元），收盤後才更新；不是券商分點資料",
    }


# 11-04 使用者：大盤／櫃買融資（只抓市場合計，不抓個股；個股融資券仍只給管理員）。
# 上市：FinMind 整體市場融資融券（免費，數字和證交所「信用交易統計」相同），一次抓 90 天；
# 上櫃：櫃買中心每日融資融券餘額表的合計列（一次一天，存本地 kv「tpex_margin:日期」；背景 sync_market_margin 慢慢補滿 90 天）。
# 11-05 使用者：加融資維持率——FinMind 的大盤維持率要付費（免費帳號回「Your level is free」），改自己算：
# Σ(各股融資餘額張數 × 1000 × 當日收盤價) ÷ 融資金額（證交所 MI_MARGN 全部＋MI_INDEX 收盤；櫃買中心融資餘額表＋上櫃收盤行情），
# 一天算一次存 kv「margin_ex3:市場:日期」（11-07 起扣除 ETF，見 _margin_ex）。兩邊都是收盤後晚上才公布，盤中沒有今天的。
TPEX_MARGIN_URL = "https://www.tpex.org.tw/www/zh-tw/margin/balance?date={date}&response=json"
TWSE_MARGIN_ALL_URL = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={date}&selectType=ALL&response=json"
TWSE_CLOSE_ALL_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={date}&type=ALLBUT0999&response=json"
TPEX_CLOSE_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={date}&type=EW&response=json"
MARGIN_CHART_DAYS = 90             # 和 K 線副圖同一段（K 線約 70 根）
TPEX_MARGIN_QUERY_FETCH = 6        # 查詢時最多當場補幾天上櫃融資（含休市日），其餘交給背景
MAINT_QUERY_FETCH = 2              # 查詢時最多當場算幾天扣除 ETF 的資料（一天要抓兩份全市場明細）；最新兩天才有線
MAINT_HISTORY_DAYS = 70            # 背景補維持率的天數（K 線那一段）
MARGIN_PUBLISH_HOUR = 21           # 晚上才公布：這之前不抓今天
MAINT_NOTE = ("融資維持率是自己算的估算值，用財經M平方公開的算法：不含 ETF（代號 0 開頭：一般／槓桿反向／債券 ETF、ETN、REITs）""的融資股票市值（融資張數 × 當日收盤價）÷ 交易所公布的融資金額總額；""和證交所的「整戶擔保維持率」（融資融券合併、上市上櫃合計，數字通常高很多）不是同一個指標")


def _margin_num(value: Any) -> float:
    try:
        return float(str(value).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def _official_json(url: str, source: str) -> Dict[str, Any]:
    """證交所／櫃買中心的 JSON；櫃買中心海外連線走 Cloudflare 缺中繼憑證，用主程式的 AIA 補憑證。"""
    kf = core()
    session = kf.get_thread_session()
    getter = getattr(kf, "_requests_get_with_aia_fallback", None) if "tpex.org.tw" in url else None
    started = time.perf_counter()
    try:
        kwargs = {"headers": {"User-Agent": "Mozilla/5.0 AceAI/1.0"}, "timeout": (4, 20)}
        response = getter(session, url, **kwargs) if getter else session.get(url, **kwargs)
        response.raise_for_status()
        payload = response.json()
        record_api_event(source, status=200, latency=time.perf_counter() - started)
    except Exception:
        record_api_event(source, status=500, latency=time.perf_counter() - started)
        raise
    return payload if isinstance(payload, dict) else {}


def _tpex_margin_fetch(day: datetime) -> Optional[Dict[str, float]]:
    """抓上櫃一天的融資融券合計（融資金額億元、融資／融券張數，含前一日）；休市存 {}；還沒公布回 None。"""
    payload = _official_json(TPEX_MARGIN_URL.format(date=day.strftime("%Y/%m/%d")), "TPEx")
    summary = ((payload.get("tables") or [{}])[0] or {}).get("summary") or []
    lots = next((r for r in summary if len(r) > 14 and "合計" in str(r[1])), None)
    money = next((r for r in summary if len(r) > 6 and "融資金" in str(r[1])), None)
    key = f"tpex_margin:{day.strftime('%Y-%m-%d')}"
    if lots and money and _margin_num(money[6]) > 0:
        out = {"margin_yi": round(_margin_num(money[6]) * 1000 / 1e8, 2), "margin_prev_yi": round(_margin_num(money[2]) * 1000 / 1e8, 2),
               "margin_lots": _margin_num(lots[6]), "margin_lots_prev": _margin_num(lots[2]),
               "short_lots": _margin_num(lots[14]), "short_lots_prev": _margin_num(lots[10])}
        local_market_cache.set_state(key, out)
        return out
    if day.date() < taipei_now().date():
        local_market_cache.set_state(key, {})           # 過去的日子沒資料＝休市，記下來不再抓
    return None


def _publish_skip(day: datetime) -> bool:
    now = taipei_now()
    return day.date() == now.date() and now.hour < MARGIN_PUBLISH_HOUR


def _tpex_margin_daily(days: int, budget: int = TPEX_MARGIN_QUERY_FETCH) -> Dict[str, Dict[str, float]]:
    daily: Dict[str, Dict[str, float]] = {}
    for day in _tpex_candidate_days(days):
        if _publish_skip(day):
            continue
        key = day.strftime("%Y-%m-%d")
        value = local_market_cache.get_state(f"tpex_margin:{key}")
        if value is None and budget > 0:
            budget -= 1
            try:
                value = _tpex_margin_fetch(day)
            except Exception:
                budget = 0                                  # 來源失敗：不再逐天重試，用已有的資料
        if value:
            daily[key] = value
        if len(daily) >= days:
            break
    return daily


def _twse_margin_daily(days: int) -> Dict[str, Dict[str, float]]:
    kf = core()
    end = taipei_now()
    started = time.perf_counter()
    try:
        raw = kf._finmind_get_data("TaiwanStockTotalMarginPurchaseShortSale",
                                   start_date=(end - timedelta(days=days * 2 + 10)).strftime("%Y-%m-%d"),
                                   end_date=end.strftime("%Y-%m-%d"), allow_empty=False)
        record_api_event("FinMindData", status=200, latency=time.perf_counter() - started)
    except Exception as exc:
        record_api_event("FinMindData", status=500, latency=time.perf_counter() - started)
        raise ToolDataError("大盤融資資料暫時無法取得") from exc
    fields = {"MarginPurchaseMoney": ("margin_yi", "margin_prev_yi", 1e8), "MarginPurchase": ("margin_lots", "margin_lots_prev", 1.0),
              "ShortSale": ("short_lots", "short_lots_prev", 1.0)}
    daily: Dict[str, Dict[str, float]] = {}
    for row in (raw.to_dict("records") if raw is not None else []):
        spec = fields.get(str(row.get("name") or ""))
        day = str(row.get("date") or "")[:10]
        if not spec or not day:
            continue
        now_key, prev_key, unit = spec
        item = daily.setdefault(day, {})
        item[now_key] = round(_margin_num(row.get("TodayBalance")) / unit, 2)
        item[prev_key] = round(_margin_num(row.get("YesBalance")) / unit, 2)
    return {d: v for d, v in daily.items() if v.get("margin_yi")}


# 11-07 使用者（「CMoney、玩股網的融資維持率都扣除 ETF，請確保扣除完整、不要漏掉」）：大盤／櫃買融資一律扣除 ETF。
# 扣除範圍＝代號 0 開頭的全部（一般 ETF、槓桿／反向 ETF、債券 ETF、主動式 ETF、ETN、REITs 受益證券）；股票、TDR 都不是 0 開頭。
# - 張數：交易所逐檔公布融資／融券今日、前日餘額 → 精確扣除。
# - 金額：交易所只公布市場合計的融資金額，不公布逐檔 → ETF 借的錢用「ETF 融資張數 × 1000 × 收盤價 × 融資成數」估算後扣掉（標估算）。
#   每日增減＝官方融資金額增減 − ETF（今日張數 − 前日張數）× 收盤價 × 融資成數，一天的資料就算得出來。
# - 維持率（11-07 改）：不含 ETF 的融資股票市值 ÷ 大盤融資金額總額（財經M平方公開的算式；玩股網扣除 ETF 的數字也是這個口徑）。
#   ETF 只從分子扣，分母不扣——ETF 借的錢沒有逐檔資料，各網站都不從分母估算扣除。
# - 收盤價：當天沒成交的用最後揭示買賣價（中價），還是沒有的記在 missing（11-06 實測上市 230 檔、上櫃 74 檔有融資的 ETF 全部有價）。
# 一天算一次存 kv「margin_ex3:市場:日期」（舊的 margin_maint、margin_ex 是舊算法，不再用）。
MARGIN_EX_FINANCING = {"twse": float(os.getenv("DISCORD_AI_MARGIN_ETF_FINANCING_TWSE", "0.6") or 0.6),
                       "tpex": float(os.getenv("DISCORD_AI_MARGIN_ETF_FINANCING_TPEX", "0.5") or 0.5)}
MARGIN_EX_HISTORY_MIN = 60          # 扣除 ETF 的逐日資料少於這麼多天：叫醒背景補
# 11-07 使用者：先改回不扣除 ETF（官方總額、含 ETF 維持率），扣除 ETF 的算法確認好再開
MARGIN_EXCLUDE_ETF = os.getenv("DISCORD_AI_MARGIN_EXCLUDE_ETF", "0").strip().lower() in ("1", "true", "yes", "on")
MAINT_NOTE_ALL = ("融資維持率是自己算的估算值：各股融資餘額張數 × 當日收盤價 ÷ 交易所公布的融資金額（含 ETF；"
                  "11/05 和愛玩股公布的上市 155.73%、上市櫃整體 154.11% 一致）；"
                  "和扣除 ETF 的算法、證交所「整戶擔保維持率」（融資融券合併、上市上櫃合計）不是同一個數字")


def is_fund_code(code: Any) -> bool:
    """代號 0 開頭＝ETF／槓桿反向 ETF／債券 ETF／ETN／REITs（不是一般股票），融資統計要扣除。"""
    return str(code or "").strip()[:1] == "0"


def _official_prices(payload: Dict[str, Any], code_names: Tuple[str, ...], close_names: Tuple[str, ...],
                     bid_names: Tuple[str, ...] = (), ask_names: Tuple[str, ...] = ()) -> Dict[str, float]:
    """{代號: 價格}：收盤價；當天沒成交的用最後揭示買賣價（兩個都有取中價，只有一個用那一個）。"""
    out: Dict[str, float] = {}
    for table in payload.get("tables") or []:
        fields = [str(f).strip() for f in table.get("fields") or []]
        pick = lambda names: next((fields.index(n) for n in names if n in fields), None)
        ki, ci, bi, ai = pick(code_names), pick(close_names), pick(bid_names), pick(ask_names)
        if ci is None or ki is None:
            continue
        for row in table.get("data") or []:
            value = _margin_num(row[ci]) if len(row) > ci else 0.0
            if value <= 0:
                bid = _margin_num(row[bi]) if bi is not None and len(row) > bi else 0.0
                ask = _margin_num(row[ai]) if ai is not None and len(row) > ai else 0.0
                value = (bid + ask) / 2 if bid > 0 and ask > 0 else (bid or ask)
            if value > 0:
                out[str(row[ki]).strip()] = value
    return out


def _margin_ex(rows: List[Dict[str, float]], prices: Dict[str, float], money_yuan: float, money_prev_yuan: float,
               market: str) -> Optional[Dict[str, Any]]:
    """rows＝逐檔 {code, lots, lots_prev, short, short_prev}；回扣除 ETF 後的一天（金額億元、張數、維持率％）。"""
    if money_yuan <= 0:
        return None
    ratio = MARGIN_EX_FINANCING.get(market, 0.6)
    fund = {"count": 0, "lots": 0.0, "lots_prev": 0.0, "short": 0.0, "short_prev": 0.0, "value": 0.0, "delta_value": 0.0}
    stock = {"lots": 0.0, "lots_prev": 0.0, "short": 0.0, "short_prev": 0.0, "value": 0.0}
    missing: List[str] = []
    for r in rows:
        code = r["code"]
        side = fund if is_fund_code(code) else stock
        for key in ("lots", "lots_prev", "short", "short_prev"):
            side[key] += r.get(key, 0.0)
        price = prices.get(code)
        if is_fund_code(code):
            if r.get("lots", 0) > 0 or r.get("lots_prev", 0) > 0:
                fund["count"] += 1
                if price:
                    fund["value"] += r.get("lots", 0.0) * 1000 * price
                    fund["delta_value"] += (r.get("lots", 0.0) - r.get("lots_prev", 0.0)) * 1000 * price
                else:
                    missing.append(code)
        elif price and r.get("lots", 0) > 0:
            stock["value"] += r["lots"] * 1000 * price
    fund_money = fund["value"] * ratio
    stock_money = money_yuan - fund_money
    if stock_money <= 0 or stock["value"] <= 0:
        return None
    change = (money_yuan - money_prev_yuan - fund["delta_value"] * ratio) if money_prev_yuan > 0 else None
    return {"money_yi": round(stock_money / 1e8, 2), "change_yi": round(change / 1e8, 2) if change is not None else None,
            "lots": stock["lots"], "lots_change": stock["lots"] - stock["lots_prev"],
            "short": stock["short"], "short_change": stock["short"] - stock["short_prev"],
            # 11-07：維持率用公認算法（財經M平方）：不含 ETF 的融資股票市值 ÷ 大盤融資金額總額（分母不扣 ETF）
            "maint": round(stock["value"] / money_yuan * 100, 2),
            "maint_all": round((stock["value"] + fund["value"]) / money_yuan * 100, 2),   # 11-07：含 ETF（預設顯示這個）
            "official_money_yi": round(money_yuan / 1e8, 2), "etf_money_yi": round(fund_money / 1e8, 2),
            "etf_lots": fund["lots"], "etf_count": fund["count"], "missing": missing[:20], "missing_count": len(missing)}


def _twse_margin_ex(day: datetime) -> Optional[Dict[str, Any]]:
    date = day.strftime("%Y%m%d")
    margin = _official_json(TWSE_MARGIN_ALL_URL.format(date=date), "TWSE")
    tables = margin.get("tables") or []
    if margin.get("stat") != "OK" or len(tables) < 2:
        return None
    money_row = next((r for r in tables[0].get("data") or [] if "融資金額" in str(r[0])), None)
    if not money_row:
        return None
    # 證交所融資融券彙總：代號、名稱、融資 買進／賣出／現金償還／前日餘額／今日餘額／限額、融券 買進／賣出／現券償還／前日餘額／今日餘額…
    rows = [{"code": str(r[0]).strip(), "lots": _margin_num(r[6]), "lots_prev": _margin_num(r[5]),
             "short": _margin_num(r[12]), "short_prev": _margin_num(r[11])}
            for r in tables[1].get("data") or [] if len(r) > 12]
    time.sleep(1.0)                                   # 證交所連打會被擋
    prices = _official_prices(_official_json(TWSE_CLOSE_ALL_URL.format(date=date), "TWSE"), ("證券代號",), ("收盤價",),
                              ("最後揭示買價",), ("最後揭示賣價",))
    return _margin_ex(rows, prices, _margin_num(money_row[5]) * 1000, _margin_num(money_row[4]) * 1000, "twse")


def _tpex_margin_ex(day: datetime) -> Optional[Dict[str, Any]]:
    date = day.strftime("%Y/%m/%d")
    table = ((_official_json(TPEX_MARGIN_URL.format(date=date), "TPEx").get("tables") or [{}])[0] or {})
    money_row = next((r for r in table.get("summary") or [] if len(r) > 6 and "融資金" in str(r[1])), None)
    if not money_row:
        return None
    # 櫃買融資融券餘額表：代號、名稱、前資餘額、資買、資賣、現償、資餘額、…、前券餘額、券賣、券買、券償、券餘額…
    rows = [{"code": str(r[0]).strip(), "lots": _margin_num(r[6]), "lots_prev": _margin_num(r[2]),
             "short": _margin_num(r[14]), "short_prev": _margin_num(r[10])}
            for r in table.get("data") or [] if len(r) > 14]
    prices = _official_prices(_official_json(TPEX_CLOSE_URL.format(date=date), "TPEx"), ("代號",), ("收盤",),
                              ("最後買價",), ("最後賣價",))
    return _margin_ex(rows, prices, _margin_num(money_row[6]) * 1000, _margin_num(money_row[2]) * 1000, "tpex")


def _margin_ex_daily(market: str, dates: List[str], budget: int) -> Dict[str, Dict[str, Any]]:
    """{日期: 扣除 ETF 的一天}：先讀 kv，新的日期優先，最多當場算 budget 天（失敗就不再試，交給背景）。"""
    out: Dict[str, Dict[str, Any]] = {}
    compute = _tpex_margin_ex if market == "tpex" else _twse_margin_ex
    for key in sorted(dates, reverse=True):
        value = local_market_cache.get_state(f"margin_ex3:{market}:{key}")
        if value is None and budget > 0:
            budget -= 1
            try:
                value = compute(datetime.strptime(key, "%Y-%m-%d"))
            except Exception:
                value, budget = None, 0
            if value is not None:
                local_market_cache.set_state(f"margin_ex3:{market}:{key}", value)
        if value:
            out[key] = value
    return out


_EX_FILL_LOCK = threading.Lock()
_EX_FILL_RUNNING: set = set()


def kick_margin_ex_backfill(market: str, dates: List[str], log: Callable[[str], None] = print) -> bool:
    """11-07 使用者（副圖只有最近兩天）：扣除 ETF 的逐日資料缺的話，開一條執行緒把近 MAINT_HISTORY_DAYS 個交易日補完
    （不靠背景排程；測試版背景關閉也會補）。同一個市場同時只跑一條；回傳這次有沒有開始補。"""
    market = "tpex" if market == "tpex" else "twse"
    missing = [d for d in sorted(dates)[-MAINT_HISTORY_DAYS:]
               if local_market_cache.get_state(f"margin_ex3:{market}:{d}") is None
               and not _publish_skip(datetime.strptime(d, "%Y-%m-%d"))]
    # 11-08 使用者（櫃買副圖只有十幾天）：上櫃官方融資合計一次只能抓一天，查詢時只補 6 天、其餘靠背景；
    # 測試版背景關閉就永遠補不滿 → 這條執行緒先把近 90 天的上櫃官方合計補齊，再補逐日明細
    official = [day for day in _tpex_candidate_days(MARGIN_CHART_DAYS) if not _publish_skip(day)
                and local_market_cache.get_state(f"tpex_margin:{day.strftime('%Y-%m-%d')}") is None] if market == "tpex" else []
    if not missing and not official:
        return False
    with _EX_FILL_LOCK:
        if market in _EX_FILL_RUNNING:
            return False
        _EX_FILL_RUNNING.add(market)
    compute = _tpex_margin_ex if market == "tpex" else _twse_margin_ex

    def run() -> None:
        nonlocal missing
        done = errors = filled = 0
        try:
            for day in official:                               # 新的日期先補；休市會記空的，不再重抓
                try:
                    _tpex_margin_fetch(day)
                    filled += 1
                except Exception as exc:
                    errors += 1
                    log(f"上櫃融資補歷史失敗｜{day:%Y-%m-%d}｜{type(exc).__name__}: {exc}")
                    if errors >= 3:
                        return
                time.sleep(0.5)
            if official:
                days = sorted(_tpex_margin_daily(MARGIN_CHART_DAYS, budget=0))
                missing = [d for d in days[-MAINT_HISTORY_DAYS:] if local_market_cache.get_state(f"margin_ex3:{market}:{d}") is None]
                log(f"上櫃融資補歷史｜官方合計補 {filled} 天｜現有 {len(days)} 個交易日")
            for key in sorted(missing, reverse=True):          # 新的日期先補
                if local_market_cache.get_state(f"margin_ex3:{market}:{key}") is not None:
                    continue
                try:
                    value = compute(datetime.strptime(key, "%Y-%m-%d"))
                    local_market_cache.set_state(f"margin_ex3:{market}:{key}", value if value is not None else {})
                    done += 1
                except Exception as exc:
                    errors += 1
                    log(f"扣除 ETF 融資補歷史失敗｜{market}｜{key}｜{type(exc).__name__}: {exc}")
                    if errors >= 3:
                        break
                time.sleep(1.5)                                # 證交所／櫃買連打會被擋
        finally:
            with _EX_FILL_LOCK:
                _EX_FILL_RUNNING.discard(market)
            log(f"扣除 ETF 融資補歷史｜{market}｜補 {done} 天｜失敗 {errors}｜原本缺 {len(missing)} 天")

    threading.Thread(target=run, daemon=True, name=f"margin-ex-{market}").start()
    return True


# 11-08 使用者（「自己算成本」）：大盤融資維持率改用逐檔成本引擎（margin_cost.py）。
# 11-08 驗證：只用證交所官方資料從 2025/10/01 重播，上市扣除 ETF 11/02～11/06 和玩股網每天都差 0.08 個百分點
# （11/06：129.76% vs 129.68%）；扣除 ETF 融資餘額＝官方總額 − 引擎 ETF 本金，和玩股網表差約 1 億（4,979.47 vs 4,978.65）。
# 重播滿 100～120 個交易日才收斂（從 34 天前開始會高 2.6 點）→ 第一次從 MARGIN_COST_START_DAYS 天前開始補，未滿 WARM_DAYS 不顯示。
# 上櫃：同一套規則還沒對上（玩股網上櫃個股維持率會在股價下跌時跳升，原因未明）→ 預設只有上市用成本引擎，上櫃照官方含 ETF。
MARGIN_COST_MARKETS = {m.strip() for m in os.getenv("DISCORD_AI_MARGIN_COST_MARKETS", "twse").split(",") if m.strip()}
MARGIN_COST_START_DAYS = 400              # 第一次重播從幾個日曆天前開始（約 270 個交易日；副圖 90 天每一天都已收斂）
MARGIN_COST_ROUND_DAYS = 4                # 背景排程每輪最多補幾個交易日（一天 2 份官方資料）
_COST_LOCKS = {"twse": threading.Lock(), "tpex": threading.Lock()}


_COST_LAST_CALL = [0.0]
COST_REQUEST_GAP = 1.5                    # 每個官方請求至少間隔幾秒（11-08 驗證時 2.6 秒、0 次重試；證交所連打會被擋）


def _throttled_json(url: str, source: str) -> Dict[str, Any]:
    gap = _COST_LAST_CALL[0] + COST_REQUEST_GAP - time.monotonic()
    if gap > 0:
        time.sleep(gap)
    _COST_LAST_CALL[0] = time.monotonic()
    return _official_json(url, source)


def _cost_day_iso(day: datetime) -> str:
    return day.strftime("%Y-%m-%d")


def sync_margin_cost(market: str, max_days: int = 10_000, log: Optional[Callable[[str], None]] = None) -> int:
    """逐日重播成本引擎到最新已公布的交易日；回傳這次處理了幾個交易日。同一個市場同時只跑一個（拿不到鎖就回 0）。
    狀態存 kv「margin_cost_state:市場」，每天結果存「margin_cost:市場:日期」（含 days＝已重播交易日數）。"""
    import margin_cost
    market = "tpex" if market == "tpex" else "twse"
    lock = _COST_LOCKS[market]
    if not lock.acquire(blocking=False):
        return 0
    done = 0
    try:
        state = local_market_cache.get_state(f"margin_cost_state:{market}") or {}
        rows = state.get("rows") or {}
        days = int(state.get("days") or 0)
        now = taipei_now().replace(tzinfo=None)
        day = (datetime.strptime(state["date"], "%Y-%m-%d") + timedelta(days=1)) if state.get("date") \
            else (now - timedelta(days=MARGIN_COST_START_DAYS))
        while day.date() <= now.date() and done < max_days:
            if day.weekday() >= 5:
                day += timedelta(days=1)
                continue
            if _publish_skip(day):
                break                                     # 今天還沒公布
            data = margin_cost.fetch_day(market, day, _throttled_json)
            if data is None and day.date() >= (now - timedelta(days=1)).date():
                break                                     # 最近一兩天沒資料：可能還沒公布，不當休市跳過
            if data:
                stats = margin_cost.step(rows, data)
                days += 1
                agg = margin_cost.aggregate(rows, market)
                agg.update(days=days, rebased=stats["rebased"])
                local_market_cache.set_state(f"margin_cost:{market}:{_cost_day_iso(day)}", agg)
                done += 1
            local_market_cache.set_state(f"margin_cost_state:{market}",
                                         {"date": _cost_day_iso(day), "days": days, "rows": rows})
            day += timedelta(days=1)
    except Exception as exc:
        if log:
            log(f"融資成本引擎｜{market}｜中斷｜{type(exc).__name__}: {exc}")
    finally:
        lock.release()
    if done and log:
        log(f"融資成本引擎｜{market}｜補 {done} 個交易日")
    return done


def kick_margin_cost(market: str, log: Callable[[str], None] = print) -> bool:
    """不等背景排程：開一條執行緒把成本引擎補到最新（同市場只跑一條）。回傳這次有沒有開始。"""
    market = "tpex" if market == "tpex" else "twse"
    if _COST_LOCKS[market].locked():
        return False
    threading.Thread(target=lambda: sync_margin_cost(market, log=log), daemon=True, name=f"margin-cost-{market}").start()
    return True


def _market_margin_cost(market: str, daily: Dict[str, Dict[str, float]], dates: List[str], base: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """成本引擎版的大盤融資（扣除 ETF）：最新交易日已收斂才回傳，否則回 None（呼叫端照官方含 ETF，並叫醒引擎）。"""
    import margin_cost
    cost = {d: local_market_cache.get_state(f"margin_cost:{market}:{d}") for d in dates}
    warm = lambda d: bool(cost.get(d)) and int(cost[d].get("days") or 0) >= margin_cost.WARM_DAYS and cost[d].get("maint_ex")
    if not warm(dates[-1]):
        return None
    change = lambda now, prev: round(now - prev, 2) if now is not None and prev is not None else None
    rows, prev = [], None
    for d in dates:
        c = cost.get(d) if warm(d) else None
        official = daily[d].get("margin_yi")
        etf = round((c["principal_all_yi"] - c["principal_ex_yi"]), 2) if c else None
        balance = round(official - etf, 2) if c and official else None
        rows.append({"date": d.replace("-", "/"), "margin_yi": balance, "change_yi": change(balance, (prev or {}).get("margin_yi")),
                     "margin_lots": c["lots_ex"] if c else None, "short_lots": c["short_ex"] if c else None,
                     "official_margin_yi": official, **({"maintenance_pct": c["maint_ex"]} if c else {})})
        prev = rows[-1]
    last, before = rows[-1], (rows[-2] if len(rows) > 1 else {})
    five = change(last["margin_yi"], rows[-6]["margin_yi"]) if len(rows) >= 6 else None
    c = cost[dates[-1]]
    return dict(base, etf_excluded=True, cost_model=True, rows=rows, data_date=last["date"],
                margin_balance_yi=last["margin_yi"], margin_change_yi=last["change_yi"], margin_change_5d_yi=five,
                margin_lots=last["margin_lots"], margin_lots_change=change(last["margin_lots"], before.get("margin_lots")),
                short_lots=last["short_lots"], short_lots_change=change(last["short_lots"], before.get("short_lots")),
                maintenance_pct=c["maint_ex"], maintenance_date=last["date"], maintenance_note=MAINT_NOTE_COST,
                official_margin_yi=last["official_margin_yi"],
                official_margin_change_yi=change(daily[dates[-1]].get("margin_yi"), daily[dates[-1]].get("margin_prev_yi")),
                etf_margin_yi=round(c["principal_all_yi"] - c["principal_ex_yi"], 2), cost_days=int(c.get("days") or 0),
                definition_note=f"交易所公布的{'上櫃' if market == 'tpex' else '上市'}融資融券，扣除 ETF（代號 0 開頭）；"
                                "融資餘額＝官方總額 − ETF 估算本金，維持率＝個股融資市值 ÷ 個股估算本金（逐檔累計融資成本），"
                                "收盤後晚上才公布、盤中沒有今天的；融資增加代表用借錢買股的部位變多，不等於一定看多或會漲")


MAINT_NOTE_COST = ("融資維持率是估算值，扣除 ETF：個股融資市值（融資張數 × 收盤價）÷ 個股估算本金；"
                   "估算本金＝逐檔每天用融資買進（成交均價）、賣出、現金償還累計的融資成本 × 融資成數 6 成（和玩股網同一算法，"
                   "11/02～11/06 自算與玩股網差 0.08 個百分點）；和證交所「整戶擔保維持率」（融資融券合併、上市上櫃合計）不是同一個數字")


MARGIN_KICK = threading.Event()           # 會員查到缺資料時叫醒背景補資料


def sync_market_margin(max_requests: int = 12, log: Optional[Callable[[str], None]] = None) -> int:
    """背景補大盤／櫃買融資：上櫃融資合計（一次一天，補滿 90 天）＋兩個市場扣除 ETF 的逐日資料（每天兩份全市場資料，補 70 天）。
    回傳這輪打了幾次。"""
    calls = errors = 0
    for day in _tpex_candidate_days(MARGIN_CHART_DAYS):
        if calls >= max_requests or errors >= 3:
            break
        if _publish_skip(day) or local_market_cache.get_state(f"tpex_margin:{day.strftime('%Y-%m-%d')}") is not None:
            continue
        calls += 1
        try:
            _tpex_margin_fetch(day)
        except Exception as exc:
            errors += 1
            if log:
                log(f"上櫃融資補資料失敗｜{day:%Y-%m-%d}｜{type(exc).__name__}: {exc}")
        time.sleep(0.5)
    for day in _tpex_candidate_days(MAINT_HISTORY_DAYS):
        key = day.strftime("%Y-%m-%d")
        if calls >= max_requests or errors >= 3:
            break
        if _publish_skip(day) or not local_market_cache.get_state(f"tpex_margin:{key}"):
            continue                                       # 休市或上櫃融資還沒補到（用它判斷交易日）
        for market, compute in (("twse", _twse_margin_ex), ("tpex", _tpex_margin_ex)):
            if calls >= max_requests or local_market_cache.get_state(f"margin_ex3:{market}:{key}") is not None:
                continue
            calls += 2
            try:
                value = compute(day)
                local_market_cache.set_state(f"margin_ex3:{market}:{key}", value if value is not None else {})
            except Exception as exc:
                errors += 1
                if log:
                    log(f"扣除 ETF 融資計算失敗｜{market}｜{key}｜{type(exc).__name__}: {exc}")
            time.sleep(1.5)
    for market in ("twse", "tpex"):                    # 11-08：成本引擎每輪補幾天（上櫃也先跑，等驗證）
        if calls >= max_requests * 2:
            break
        calls += 2 * sync_margin_cost(market, max_days=MARGIN_COST_ROUND_DAYS, log=log)
    if calls and log:
        log(f"大盤／櫃買融資｜本輪打 {calls} 次｜失敗 {errors}")
    return calls


def get_market_margin(market: str = "twse", days: int = MARGIN_CHART_DAYS) -> Dict[str, Any]:
    """大盤（上市）或櫃買（上櫃）融資融券：近 days 天的融資金額（億元）、每日增減、融資／融券張數、融資維持率（估算）；
    最新一天另外整理較前一日、近 5 個交易日變化。
    11-07 使用者（「先改回沒有扣除 ETF 的版本，確認好再改」）：預設用交易所公布的官方總額（含 ETF），維持率也含 ETF
    （各股融資張數 × 收盤 ÷ 融資金額；11/05 和愛玩股公布的上市 155.73%、整體 154.11% 完全一致）。
    扣除 ETF 的算法還在跟使用者確認，留在 MARGIN_EXCLUDE_ETF（環境變數 DISCORD_AI_MARGIN_EXCLUDE_ETF=1 才開）。
    維持率要逐天抓全市場明細：查詢時當場算最新 MAINT_QUERY_FETCH 天，缺的歷史當場開執行緒補（kick_margin_ex_backfill）。"""
    tpex = str(market).lower() == "tpex"
    daily = _tpex_margin_daily(days) if tpex else _twse_margin_daily(days)
    if not daily:
        raise ToolDataError(f"{'櫃買' if tpex else '大盤'}融資資料暫時無法取得")
    dates = sorted(daily)[-days:]
    mk = "tpex" if tpex else "twse"
    base0 = {"market": mk, "scope": "上櫃" if tpex else "上市（集中市場）", "index_name": "櫃買指數" if tpex else "加權指數",
             "unit": "億元", "maintenance_reference": {"大盤偏低（常見說法）": "150～160%", "大盤相對安全": "170%",
                                                     "個股追繳": "130%", "個股留意斷頭": "140%"}}
    if mk in MARGIN_COST_MARKETS and not MARGIN_EXCLUDE_ETF:
        # 11-08：成本引擎（和玩股網同一算法）已收斂就用它；引擎落後最新交易日或還沒收斂就開執行緒補，這次先照官方含 ETF
        state_date = (local_market_cache.get_state(f"margin_cost_state:{mk}") or {}).get("date") or ""
        if state_date < dates[-1]:
            kick_margin_cost(mk)
        result = _market_margin_cost(mk, daily, dates, dict(base0, ex_backfilling=state_date < dates[-1]))
        if result is not None:
            return result
    ex = _margin_ex_daily("tpex" if tpex else "twse", dates, MAINT_QUERY_FETCH)
    backfilling = False
    if (tpex and len(dates) < min(days, 60)) or len([d for d in dates if d in ex]) < min(len(dates), MARGIN_EX_HISTORY_MIN):
        MARGIN_KICK.set()                                  # 歷史還沒補滿：叫醒背景
        if tpex:
            TPEX_INST_KICK.set()
        # 11-07：不等背景排程，當場開執行緒補逐日明細（維持率歷史；同市場同時只跑一條）
        backfilling = kick_margin_ex_backfill("tpex" if tpex else "twse", dates) or ("tpex" if tpex else "twse") in _EX_FILL_RUNNING
    change = lambda now, prev: round(now - prev, 2) if now is not None and prev else None
    # 11-07 Log：AI 規則提到的門檻放進資料（事實核對才不會把 150% 當成對不上的數字刪句）
    cost_building = mk in MARGIN_COST_MARKETS and not MARGIN_EXCLUDE_ETF
    base = dict(base0, ex_backfilling=backfilling or cost_building,
                **({"cost_status": "扣除 ETF 的融資成本還在累計（要滿約 120 個交易日），這次先用官方含 ETF 數字"} if cost_building else {}))
    if not MARGIN_EXCLUDE_ETF:
        rows = [{"date": d.replace("-", "/"), "margin_yi": daily[d].get("margin_yi"),
                 "change_yi": change(daily[d].get("margin_yi"), daily[d].get("margin_prev_yi")),
                 "margin_lots": daily[d].get("margin_lots"), "short_lots": daily[d].get("short_lots"),
                 **({"maintenance_pct": ex[d]["maint_all"]} if ex.get(d, {}).get("maint_all") else {})} for d in dates]
        last = daily[dates[-1]]
        five = round(rows[-1]["margin_yi"] - rows[-6]["margin_yi"], 2) if len(rows) >= 6 else None
        latest_maint = next(((r["date"], r["maintenance_pct"]) for r in reversed(rows) if r.get("maintenance_pct")), None)
        return dict(base, etf_excluded=False, rows=rows, data_date=rows[-1]["date"],
                    margin_balance_yi=last.get("margin_yi"), margin_change_yi=change(last.get("margin_yi"), last.get("margin_prev_yi")),
                    margin_change_5d_yi=five, margin_lots=last.get("margin_lots"),
                    margin_lots_change=change(last.get("margin_lots"), last.get("margin_lots_prev")),
                    short_lots=last.get("short_lots"), short_lots_change=change(last.get("short_lots"), last.get("short_lots_prev")),
                    maintenance_pct=latest_maint[1] if latest_maint else None,
                    maintenance_date=latest_maint[0] if latest_maint else "",
                    maintenance_note=MAINT_NOTE_ALL,
                    definition_note=f"交易所公布的{'上櫃' if tpex else '上市'}融資融券餘額（市場合計，含 ETF），收盤後晚上才公布、盤中沒有今天的；"
                                    "融資增加代表用借錢買股的部位變多，不等於一定看多或會漲")
    rows = []
    for d in dates:
        e = ex.get(d)
        rows.append({"date": d.replace("-", "/"),
                     "margin_yi": e["money_yi"] if e else None, "change_yi": e.get("change_yi") if e else None,
                     "margin_lots": e["lots"] if e else None, "short_lots": e["short"] if e else None,
                     "official_margin_yi": daily[d].get("margin_yi"),
                     **({"maintenance_pct": e["maint"]} if e and e.get("maint") else {})})
    last_day = next((d for d in reversed(dates) if d in ex), None)
    last_official = daily[dates[-1]]
    base = dict(base, rows=rows, maintenance_note=MAINT_NOTE,
                official_margin_yi=last_official.get("margin_yi"),
                official_margin_change_yi=change(last_official.get("margin_yi"), last_official.get("margin_prev_yi")),
                official_margin_lots=last_official.get("margin_lots"),
                definition_note=f"交易所公布的{'上櫃' if tpex else '上市'}融資融券，扣除 ETF（代號 0 開頭：一般／槓桿反向／債券 ETF、ETN、REITs）"
                                "後的個股部分；金額是估算（交易所不公布逐檔融資金額），收盤後晚上才公布、盤中沒有今天的；"
                                "融資增加代表用借錢買股的部位變多，不等於一定看多或會漲")
    if last_day is None:                               # 扣除 ETF 的資料一天都沒算到：照實說是含 ETF 的官方總額
        return dict(base, etf_excluded=False, data_date=dates[-1].replace("-", "/"),
                    margin_balance_yi=last_official.get("margin_yi"),
                    margin_change_yi=base["official_margin_change_yi"], margin_change_5d_yi=None,
                    margin_lots=last_official.get("margin_lots"),
                    margin_lots_change=change(last_official.get("margin_lots"), last_official.get("margin_lots_prev")),
                    short_lots=last_official.get("short_lots"),
                    short_lots_change=change(last_official.get("short_lots"), last_official.get("short_lots_prev")),
                    maintenance_pct=None, maintenance_date="")
    e = ex[last_day]
    idx = dates.index(last_day)
    back = dates[idx - 5] if idx >= 5 else None
    five = round(e["money_yi"] - ex[back]["money_yi"], 2) if back and back in ex else None
    return dict(base, etf_excluded=True, data_date=last_day.replace("-", "/"),
                margin_balance_yi=e["money_yi"], margin_change_yi=e.get("change_yi"), margin_change_5d_yi=five,
                margin_lots=e["lots"], margin_lots_change=e["lots_change"],
                short_lots=e["short"], short_lots_change=e["short_change"],
                maintenance_pct=e.get("maint"), maintenance_date=last_day.replace("-", "/"),
                etf_margin_yi=e.get("etf_money_yi"), etf_lots=e.get("etf_lots"), etf_count=e.get("etf_count"),
                etf_missing_price=e.get("missing_count", 0),
                official_margin_yi=e.get("official_money_yi") or base["official_margin_yi"],
                ex_history_days=len([d for d in dates if d in ex]))


# 11-05 使用者：個股融資（所有人可問）＋融資維持率（估算）。FinMind TaiwanStockMarginPurchaseShortSale（免費，只有張數、沒有金額）；
# 個股維持率沒有公開資料 → 用每天的融資增減 × 當天收盤價推算融資平均成本（融資減少時照平均成本等比例扣掉），
# 維持率 ≈ 收盤價 ÷（融資平均成本 × 融資成數）× 100；融資成數上市 6 成、上櫃 5 成（一般規定，個股可能被調降）。
STOCK_MARGIN_FINANCING = {"twse": 0.6, "tpex": 0.5}
STOCK_MAINT_NOTE = ("個股融資維持率是估算：用近 {days} 個交易日每天的融資增減 × 當天收盤價推算融資平均成本，"
                    "維持率 ≈ 收盤價 ÷（融資平均成本 × 融資成數 {ratio:.0%}）；起算日之前的融資部位當成起算日收盤價買進，實際成本不同會有誤差")


def get_stock_margin(stock_code: str, days: int = MARGIN_CHART_DAYS) -> Dict[str, Any]:
    """個股融資融券（張）：近 days 天的融資餘額、每日增減、融券餘額，最新一天的較前一日、近 5 個交易日、券資比，以及融資維持率（估算）。"""
    code, name = _stock_identity(stock_code)
    if code in INDEX_CODES or code in FUTURES_CODES:
        raise ToolDataError("指數和台指期沒有個股融資，請改問大盤或櫃買融資")
    kf = core()
    end = taipei_now()
    started = time.perf_counter()
    try:
        raw = kf._finmind_get_data("TaiwanStockMarginPurchaseShortSale", data_id=code,
                                   start_date=(end - timedelta(days=200)).strftime("%Y-%m-%d"),
                                   end_date=end.strftime("%Y-%m-%d"), allow_empty=False)
        record_api_event("FinMindData", status=200, latency=time.perf_counter() - started)
    except Exception as exc:
        record_api_event("FinMindData", status=500, latency=time.perf_counter() - started)
        raise ToolDataError(f"{name or code} 融資資料暫時無法取得") from exc
    daily: Dict[str, Dict[str, float]] = {}
    for row in (raw.to_dict("records") if raw is not None else []):
        day = str(row.get("date") or "")[:10]
        if day:
            daily[day] = {"margin": _margin_num(row.get("MarginPurchaseTodayBalance")),
                          "margin_prev": _margin_num(row.get("MarginPurchaseYesterdayBalance")),
                          "short": _margin_num(row.get("ShortSaleTodayBalance")),
                          "short_prev": _margin_num(row.get("ShortSaleYesterdayBalance"))}
    if not daily:
        raise ToolDataError(f"{name or code} 沒有融資資料（可能不能融資）")
    try:
        frame = closed_frame(_load_price_bundle(code))
        closes = {f"{pd.Timestamp(ts):%Y-%m-%d}": float(value) for ts, value in frame["Close"].items() if value == value}
    except Exception:
        closes = {}
    try:
        market = local_market_cache.stock_markets([code]).get(code) or "twse"
    except Exception:
        market = "twse"
    ratio = STOCK_MARGIN_FINANCING.get(market, 0.6)
    # 融資平均成本：第一天的餘額當成當天收盤買進；之後增加照當天收盤加進去、減少照平均成本等比例扣掉
    maint: Dict[str, float] = {}
    cost_total, held, basis_days = None, 0.0, 0
    for day in sorted(daily):
        close, balance = closes.get(day), daily[day]["margin"]
        if close is None:
            continue
        if cost_total is None:
            cost_total, held = balance * close, balance
        else:
            if balance > held:
                cost_total += (balance - held) * close
            elif held > 0:
                cost_total *= balance / held
            held = balance
        basis_days += 1
        if held > 0 and cost_total > 0:
            maint[day] = round(close / (cost_total / held * ratio) * 100, 2)
    dates = sorted(daily)[-days:]
    rows = [{"date": d.replace("-", "/"), "margin_lots": daily[d]["margin"], "change_lots": daily[d]["margin"] - daily[d]["margin_prev"],
             "short_lots": daily[d]["short"], **({"maintenance_pct": maint[d]} if d in maint else {})} for d in dates]
    last = daily[dates[-1]]
    five = rows[-1]["margin_lots"] - rows[-6]["margin_lots"] if len(rows) >= 6 else None
    latest_maint = next(((r["date"], r["maintenance_pct"]) for r in reversed(rows) if r.get("maintenance_pct")), None)
    return {
        "stock_code": code, "stock_name": name, "market": market, "data_date": rows[-1]["date"], "unit": "張",
        "margin_lots": last["margin"], "margin_lots_change": last["margin"] - last["margin_prev"], "margin_change_5d_lots": five,
        "short_lots": last["short"], "short_lots_change": last["short"] - last["short_prev"],
        "short_margin_ratio_pct": round(last["short"] / last["margin"] * 100, 2) if last["margin"] else None,
        "maintenance_pct": latest_maint[1] if latest_maint and basis_days >= 20 else None,
        "maintenance_date": latest_maint[0] if latest_maint and basis_days >= 20 else "",
        "maintenance_note": STOCK_MAINT_NOTE.format(days=basis_days, ratio=ratio) if basis_days >= 20 else "股價資料不足 20 天，不估算維持率",
        "rows": rows,
        "definition_note": "交易所公布的個股融資融券餘額（張），收盤後晚上才公布、盤中沒有今天的；融資增加代表用借錢買這檔的部位變多，不等於會漲",
    }


TOOL_REGISTRY: Dict[str, Callable[..., Dict[str, Any]]] = {
    "get_chart_panel": get_chart_panel,
    "get_sheet_stock_chips": get_sheet_stock_chips,
    "get_top_warrant_buy_stocks": get_top_warrant_buy_stocks,
    "get_cost_position_context": get_cost_position_context,
    "get_branch_stock_position": get_branch_stock_position,
    "get_stock_overview": get_stock_overview,
    "get_technical_analysis": get_technical_analysis,
    "get_volume_profile": get_volume_profile,
    "get_futures_positions": get_futures_positions,
    "get_institutional_flow": get_institutional_flow,
    "get_market_institutional": get_market_institutional,
    "get_market_margin": get_market_margin,
    "get_stock_margin": get_stock_margin,
    "get_retail_futures": get_retail_futures,
    "get_market_breadth": get_market_breadth,
    "get_index_contribution": get_index_contribution,
    "get_warrant_branch": get_warrant_branch,
    "get_high_winrate_branches_buying": get_high_winrate_branches_buying,
    "get_branch_performance": get_branch_performance,
    "get_branch_recent_trades": get_branch_recent_trades,
    "get_branch_event_window": get_branch_event_window,
    "get_branch_warrant_detail": get_branch_warrant_detail,
    "get_branch_stock_history": get_branch_stock_history,
    "get_branch_winrate_rank": get_branch_winrate_rank,
    "get_recent_news": get_recent_news,
    "query_google_sheet": query_google_sheet,
    "get_branch_event_performance": get_branch_event_performance,
    "detect_current_branch_events": detect_current_branch_events,
    "get_branch_recent_behavior": get_branch_recent_behavior,
}

_CANCELLABLE_TOOLS = {"get_warrant_branch", "get_high_winrate_branches_buying"}

TOOL_DESCRIPTIONS: Dict[str, str] = {
    "get_stock_margin": "個股融資融券（張）：近 90 天融資餘額與每日增減、融券、券資比、融資維持率估算，收盤後晚上公布（參數 stock_code）",
    "get_market_margin": "大盤（上市）或櫃買（上櫃）融資融券餘額：融資金額億元、融資／融券張數、較前一日與近 5 日變化，收盤後晚上公布（參數 market=twse／tpex）",
    "get_top_warrant_buy_stocks": "權證共識淨買超排行：讀「快取_TOP15共識淨買超」最新統計日期的名次（參數 limit）",
    "get_cost_position_context": "持股成本相對現價、均線、大量區、布林的位置與上下關鍵價位（參數 stock_code, cost_price）",
    "get_sheet_stock_chips": "個股權證籌碼（Google Sheet 優先）：回測追蹤分點近期 A~E 事件、部位狀態、減碼出清、勝率（參數 stock_code, days）",
    "get_branch_stock_position": "分點在某股票的部位是否還在（回測 FIFO 狀態＋每日賣出明細）（參數 branch_name, stock_code）",
    "get_stock_overview": "股價概況：收盤、漲跌幅、成交量、均量、量比（參數 stock_code）",
    "get_technical_analysis": "技術面：MA5/10/20/60、均線排列、MA20突破跌破、KD、MACD、OSC、布林（參數 stock_code）",
    "get_futures_positions": "三大法人台指期未平倉口數與前一日變化（不需參數）；含避險部位，僅供參考",
    "get_market_breadth": "盤面廣度：加權／櫃買漲跌 vs 多數個股（或類股）中位數漲跌、上漲家數，用來回答「是不是只有權值股在動」（不需參數）",
    "get_volume_profile": "大量區：最大／第二大量區價格、現價位置、突破跌破回踩、價量型態（參數 stock_code）",
    "get_warrant_branch": "個股近N日權證分點買賣超排行與ABCDE事件（參數 stock_code, days=5/10/20）",
    "get_high_winrate_branches_buying": "個股近期買超分點 join 歷史勝率（參數 stock_code, days）",
    "get_branch_performance": "分點歷史勝率／加權報酬／事件數／持有天數，可指定A~E（參數 branch_name, event_type）",
    "get_branch_recent_trades": "分點近10日買賣哪些股票（參數 branch_name, 可選 stock_code）",
    "get_branch_stock_history": "分點在某股票的ABCDE歷史事件與勝敗（參數 branch_name, stock_code）",
    "get_branch_winrate_rank": "近10日分點勝率排行（無參數）",
    "get_recent_news": "個股近期新聞（參數 stock_code）",
    "query_google_sheet": "條件式查詢回測 Google Sheet 白名單工作表（需 worksheet 與至少一個篩選條件）",
    "get_branch_event_performance": "分點 × A~E 事件的原始勝率、小樣本修正勝率、樣本數、未完成數（參數 branch_name, event_type）",
    "detect_current_branch_events": "分點近N交易日在某股票觸發哪些 A~E 事件（參數 stock_code, branch_name）",
    "get_branch_recent_behavior": "分點近期操作習性：同股票本輪操作與近期所有股票（參數 branch_name, 可選 stock_code）",
}

_TOOL_FAILURE_MESSAGES.update({
    "get_top_warrant_buy_stocks": "權證淨買超排行目前無法取得",
    "get_cost_position_context": "成本位置資料目前無法取得",
    "get_sheet_stock_chips": "分點籌碼資料目前無法取得",
    "get_branch_stock_position": "分點部位資料目前無法取得",
    "get_branch_event_performance": "分點事件別績效目前無法取得",
    "detect_current_branch_events": "分點目前事件資料無法取得",
    "get_branch_recent_behavior": "分點近期操作資料無法取得",
})


def frame_fingerprint(frame):
    """Hash the exact confirmed raw OHLCV window actually consumed by scoring."""
    import hashlib
    rows = frame.sort_index().iloc[::-1]
    raw = "|".join(f"{pd.Timestamp(i).strftime('%Y-%m-%d')},{float(r['Open']):.4f},{float(r['High']):.4f},{float(r['Low']):.4f},{float(r['Close']):.4f},{float(r.get('Volume', 0)):.0f}" for i, r in rows.iterrows())
    return hashlib.md5(raw.encode()).hexdigest()[:12] if len(rows) else ""

def analysis_fingerprint(raw_fp, actions):
    import hashlib, json
    payload = {"algorithm": "score-input-v3", "raw": raw_fp, "actions": actions.get("items") or [],
               "coverage": actions.get("complete", False), "window": local_market_cache.KEEP_DAYS,
               "deduction_days": MA_DEDUCTION_DAYS, "flat_ratio": 0.0002,
               "settings": {k: v for k, v in globals().items() if k.isupper() and isinstance(v, (int, float, str, bool))
                            and any(x in k for x in ("ZONE", "PROFILE", "MA_", "PRICE_DAYS"))}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]

def source_stamp(code):
    actions = local_market_cache.get_state(f"corporate_snapshot_v2_{code}", {})
    actions = actions or (_CORP_CACHE.get(str(code)) or ("", None))[1] or {}
    return analysis_fingerprint(local_market_cache.bars_fingerprint(code), actions)

def score_basis(tech):
    basis = str(tech.get("signal_status") or "")
    if tech.get("input_fp"):
        basis += "｜fp=" + tech["input_fp"]
    if tech.get("source_fp"):
        basis += "｜src=" + tech["source_fp"]
    return basis
