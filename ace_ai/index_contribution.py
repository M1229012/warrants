"""指數貢獻點數：誰把加權／櫃買指數拉上去、誰把它拖下來。

核心不是單看漲跌幅，而是依交易所的發行量加權公式，把所有指數成分股納入後計算個股對指數點數的影響。

官方公式：指數 = 成分股總發行市值 ÷ 當日基值 × 100。
因此收盤後以官方收盤指數與完整成分母體的收盤總市值反推當日換算係數，再計算每檔：

    某股貢獻點數 = (今日計算價格 - 前一交易日價格) × 當日發行股數 × 當日換算係數

資料與執行策略：
- TPEx：優先直接使用櫃買中心公開的「櫃買指數成分股」名冊與發行股數。
- TAIEX：依證交所正式編製要點，以所有符合納入規則的上市普通股與官方發行股數重建；
  證交所每日精確成分權重檔屬 Data E-Shop 商品，未取得該授權檔時不宣稱為官方公布權重。
- 收盤後：使用本地全市場官方日 K，所有可辨識成分股都參與計算，不做前 N 大權值股截斷。
- 盤中：先用奇摩批次報價把所有成分股抓完（依昨日市值由大到小），指數基準看 TWSE MIS；
  11-02 起不因前幾名確定就提前停止，再小的成分股都要算。11-03 起昨收也以奇摩為準（本地日K只當備援），
  本地沒有日K的成分股照樣算，分母才是完整的成分股市值。
  同時設總時間預算，連線慢時直接回傳目前已取得結果，不讓 Discord 問答卡死。
- 奇摩整批沒回才用 MIS 補；若 MIS 也完全失敗，才退回原本少量 Fugle 單股即時報價；不逐檔掃全市場。

盤中結果一律標示「估算」與市值涵蓋率；收盤後依完整母體計算，並在 log 留下成分數、價格覆蓋率與指數殘差供對帳。
"""
from __future__ import annotations

import csv
import io
import threading
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import local_market_cache
import warrant_ai_tools as tools

TWSE_INFO_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TPEX_INFO_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
TPEX_CONSTITUENTS_URL = "https://www.tpex.org.tw/openapi/v1/tpex_index_consti"
TWSE_CLOSE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_INDEX_CLOSE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX"
TPEX_CLOSE_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TPEX_INDEX_CLOSE_URL = "https://www.tpex.org.tw/openapi/v1/tpex_index"
TWSE_NEWLIST_CSV_URL = "https://www.twse.com.tw/company/newlisting?response=open_data"
MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
HEADERS = {"User-Agent": "Mozilla/5.0 AceAI/1.0", "Accept": "application/json"}
MIS_HEADERS = {
    "User-Agent": "Mozilla/5.0 AceAI/1.0",
    "Accept": "application/json",
    "Referer": "https://mis.twse.com.tw/stock/index.jsp",
}
SHARES_STATE_KEY = "index_components_v17"
SHARES_TTL_DAYS = max(1, tools._env_int("DISCORD_AI_SHARES_TTL_DAYS", 7))
SHARES_HTTP_TIMEOUT = max(3.0, tools._env_float("DISCORD_AI_SHARES_HTTP_TIMEOUT", 7.0))
_SHARES_REFRESH_LOCK = threading.Lock()
_SHARES_REFRESHING = [False]

# 舊設定保留作 MIS 完全失敗時的少量 Fugle 備援，不拿它當全市場 TOP5。
LIVE_TOP_TWSE = max(3, tools._env_int("DISCORD_AI_CONTRIB_LIVE_TWSE", 12))
LIVE_TOP_TPEX = max(3, tools._env_int("DISCORD_AI_CONTRIB_LIVE_TPEX", 6))

# 盤中批次抓取：總時間預算是「每個市場」各一份，一題只算問到的市場，避免網路慢時 Discord 逾時。
# 收盤後、官方收盤檔尚未發布時要不要給估算榜（所有成分股用即時報價估算，標「收盤暫定」）。
# 11-02 使用者：正式資料出來前都看即時，預設打開；官方檔更新後自動換正式榜。設 0 退回「請稍後再查」。
PENDING_CLOSE_ESTIMATE = bool(tools._env_int("DISCORD_AI_CONTRIB_PENDING_ESTIMATE", 1))


class OfficialClosePending(tools.ToolDataError):
    """指數已到今天，但全市場官方收盤檔還停在前一個交易日。"""


class MarketClosedToday(tools.ToolDataError):
    """開盤時間到了，指數的日期卻還停在前一個交易日：今天沒有盤中報價（國定假日、颱風假休市）。"""


# 11-02 使用者：再小的成分股都要算，大盤差的日子相對強的小股票才看得到。整個市場奇摩約 20 秒，一題只算問到的市場。
LIVE_BUDGET_SECONDS = max(3.0, tools._env_float("DISCORD_AI_CONTRIB_BUDGET", 25.0))
SUMMARY_TOP = 5          # 圖卡摘要與集中度固定看前五大；榜單可以列更多
LIVE_BATCH_SIZE = max(20, tools._env_int("DISCORD_AI_CONTRIB_BATCH_SIZE", 70))
LIVE_MAX_TWSE = max(LIVE_BATCH_SIZE, tools._env_int("DISCORD_AI_CONTRIB_MAX_TWSE", 5000))
LIVE_MAX_TPEX = max(LIVE_BATCH_SIZE, tools._env_int("DISCORD_AI_CONTRIB_MAX_TPEX", 5000))
LIVE_MIS_TIMEOUT = max(2.0, tools._env_float("DISCORD_AI_CONTRIB_MIS_TIMEOUT", 4.5))
LIVE_CACHE_SECONDS = max(5, tools._env_int("DISCORD_AI_CONTRIB_CACHE_SECONDS", 20))
# 一般上市櫃普通股每日 ±10%；只拿來判斷「未抓股票理論上是否仍可能擠進 TOP5」。
DAILY_LIMIT_PCT = max(10.0, tools._env_float("DISCORD_AI_CONTRIB_DAILY_LIMIT_PCT", 10.0))

INDEX_OF = {"twse": ("TAIEX", "加權指數"), "tpex": ("TPEX", "櫃買指數")}
MIS_PREFIX = {"twse": "tse", "tpex": "otc"}
MIS_BENCHMARK = {"twse": "tse_t00.tw", "tpex": "otc_o00.tw"}

# 同一時間很多會員問同一題時，共享 20 秒批次報價快取，避免把官方端點打爆。
_MIS_LOCK = threading.Lock()
_MIS_CACHE: Dict[str, Dict[str, Any]] = {
    "twse": {"at": 0.0, "quotes": {}, "benchmark": {}},
    "tpex": {"at": 0.0, "quotes": {}, "benchmark": {}},
}


def _number(value: Any) -> float:
    try:
        text = str(value).replace(",", "").replace("+", "").strip()
        if text in ("", "-", "--", "---", "null", "None"):
            return 0.0
        return float(text)
    except (TypeError, ValueError):
        return 0.0


def _parse_yyyymmdd(value: Any) -> Optional[date]:
    text = str(value or "").strip().replace("/", "").replace("-", "")
    if not text:
        return None
    try:
        if len(text) == 7 and text.isdigit():  # ROC yyyMMdd
            return date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:7]))
        if len(text) == 8 and text.isdigit():
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None
    return None


def _twse_normal_inclusion_date(listed: date) -> date:
    """官方規則：新上市滿一個完整日曆月後，於次月第一個交易日納入。

    這裡先算該月曆月的月初日期；實際第一交易日由『查詢日 >= 此日期』判斷。
    例：7/23 上市 -> 9/1 起具備一般納入資格；8/11 上市 -> 10/1 起。
    """
    year, month = listed.year, listed.month + 2
    while month > 12:
        year += 1
        month -= 12
    return date(year, month, 1)


def _fetch_twse_newlisting_notes(session) -> Dict[str, str]:
    """最近上市公司備註，用來辨識『櫃轉市等上市當日即納入』的官方例外。"""
    try:
        response = session.get(TWSE_NEWLIST_CSV_URL, headers=HEADERS,
                               timeout=(min(3.0, SHARES_HTTP_TIMEOUT), SHARES_HTTP_TIMEOUT))
        response.raise_for_status()
        text = response.content.decode("utf-8-sig", errors="replace")
        rows = list(csv.DictReader(io.StringIO(text)))
        out: Dict[str, str] = {}
        for row in rows:
            code = str(row.get("公司代號") or "").strip()
            if code:
                out[code] = str(row.get("備註") or "").strip()
        return out
    except Exception:
        return {}


def _twse_include_now(code: str, listed: Optional[date], note: str, as_of: date) -> bool:
    if listed is None:
        return True
    # 編製要點明定的上市當日納入例外；近期上市清單能明確辨識者直接採用。
    immediate_words = ("櫃轉市", "金融控股", "投資控股", "分割", "轉換股份", "新設公司")
    if any(word in str(note or "") for word in immediate_words):
        return as_of >= listed
    return as_of >= _twse_normal_inclusion_date(listed)


def _find_key(row: Dict[str, Any], needles: Tuple[str, ...]) -> str:
    for key in row.keys():
        low = str(key).lower().replace(" ", "")
        if all(n.lower().replace(" ", "") in low for n in needles):
            return str(key)
    return ""


def _parse_tpex_constituents(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """解析 TPEx 官方「櫃買指數成分股」名冊。

    此端點本質上提供「成分股名冊」，不假設它一定帶發行股數。欄位名稱曾有版本差異，
    因此先吃已知欄位，再以「值為 4 碼股票代號」做保守回退。發行股數改由官方公司
    基本資料 mopsfin_t187ap03_O 補入，避免把名冊欄位誤認成股數。
    """
    out: Dict[str, Dict[str, Any]] = {}
    known_code_keys = (
        "SecuritiesCompanyCode", "SecuritiesCode", "StockCode", "Code", "ticker",
        "股票代號", "證券代號", "代號",
    )
    known_name_keys = (
        "CompanyAbbreviation", "CompanyName", "SecuritiesName", "StockName", "Name", "name",
        "股票名稱", "證券名稱", "名稱",
    )
    for row in rows or []:
        code = ""
        for key in known_code_keys:
            value = str(row.get(key) or "").strip()
            if len(value) == 4 and value.isdigit():
                code = value
                break
        if not code:
            # 只在沒有已知欄位時回退；排除日期/指數值等非 4 碼代號。
            candidates = []
            for key, value in row.items():
                text = str(value or "").strip()
                key_text = str(key).lower()
                if len(text) == 4 and text.isdigit() and not any(x in key_text for x in ("date", "year", "日期", "年度")):
                    candidates.append(text)
            if len(candidates) == 1:
                code = candidates[0]
        if not code:
            continue
        name = ""
        for key in known_name_keys:
            value = str(row.get(key) or "").strip()
            if value:
                name = value
                break
        out[code] = {
            "market": "tpex",
            "name": name or code,
            "source": "TPEx官方櫃買指數成分股OpenAPI",
            "exact_membership": True,
        }
    return out


def _fetch_components() -> Dict[str, Dict[str, Any]]:
    """以官方公開資料建立指數母體與發行股數。

    TWSE：上市公司基本資料提供「已發行普通股數或 TDR 原股發行股數」，再依 TAIEX
          編製要點的新上市納入規則處理。免費 OpenAPI 沒有每日 TAIEX 官方權重檔。
    TPEx：櫃買指數成分股端點只當作「官方成分名冊」；股數一律由上櫃公司基本資料
          IssueShares 補入。若名冊端點異常，才退回公司基本資料全集，並在 log 標記備援。
    """
    session = tools.core().get_thread_session()
    today = tools.taipei_now().date()
    components: Dict[str, Dict[str, Any]] = {}

    started = time.perf_counter()
    response = session.get(TWSE_INFO_URL, headers=HEADERS,
                           timeout=(min(3.0, SHARES_HTTP_TIMEOUT), SHARES_HTTP_TIMEOUT))
    response.raise_for_status()
    twse_rows = response.json() or []
    tools.record_api_event("TWSE-OpenAPI", status=200, latency=time.perf_counter() - started)
    newlisting_notes = _fetch_twse_newlisting_notes(session)
    for row in twse_rows:
        code = str(row.get("公司代號") or "").strip()
        shares = _number(row.get("已發行普通股數或TDR原股發行股數"))
        if not (len(code) == 4 and code.isdigit() and shares > 0):
            continue
        listed = _parse_yyyymmdd(row.get("上市日期"))
        if not _twse_include_now(code, listed, newlisting_notes.get(code, ""), today):
            continue
        components[code] = {
            "market": "twse", "shares": shares,
            "name": str(row.get("公司簡稱") or code).strip(),
            "listed_date": listed.isoformat() if listed else "",
            "source": "TWSE官方編製規則＋上市公司基本資料", "exact_membership": False,
        }

    # TPEx 公司基本資料先抓：它是股數的官方來源。
    started = time.perf_counter()
    response = session.get(TPEX_INFO_URL, headers=HEADERS,
                           timeout=(min(3.0, SHARES_HTTP_TIMEOUT), SHARES_HTTP_TIMEOUT))
    response.raise_for_status()
    tpex_basic_rows = response.json() or []
    tools.record_api_event("TPEx-OpenAPI", status=200, latency=time.perf_counter() - started)
    tpex_basic: Dict[str, Dict[str, Any]] = {}
    for row in tpex_basic_rows:
        code = str(row.get("SecuritiesCompanyCode") or row.get("公司代號") or "").strip()
        shares = _number(row.get("IssueShares") or row.get("已發行普通股數或TDR原股發行股數"))
        if not (len(code) == 4 and code.isdigit() and shares > 0):
            continue
        tpex_basic[code] = {
            "market": "tpex", "shares": shares,
            "name": str(row.get("CompanyAbbreviation") or row.get("公司簡稱") or code).strip(),
            "source": "TPEx官方公司基本資料", "exact_membership": False,
        }

    tpex_members: Dict[str, Dict[str, Any]] = {}
    try:
        started = time.perf_counter()
        response = session.get(TPEX_CONSTITUENTS_URL, headers=HEADERS,
                               timeout=(min(3.0, SHARES_HTTP_TIMEOUT), SHARES_HTTP_TIMEOUT))
        response.raise_for_status()
        raw_members = response.json() or []
        tools.record_api_event("TPEx-OpenAPI", status=200, latency=time.perf_counter() - started)
        tpex_members = _parse_tpex_constituents(raw_members)
        print(
            f"📐 TPEx 官方櫃買指數名冊：raw={len(raw_members):,}｜解析={len(tpex_members):,}｜公司基本={len(tpex_basic):,}",
            flush=True,
        )
        # 櫃買指數涵蓋數百檔；過小代表 schema/端點異常，不拿不完整名冊當真。
        if len(tpex_members) < 100:
            tpex_members = {}
    except Exception as exc:
        print(f"⚠️ TPEx 指數成分股端點失敗，改用官方公司基本資料備援｜{tools.err_text(exc)}", flush=True)

    if tpex_members:
        missing_shares = 0
        for code, member in tpex_members.items():
            basic = tpex_basic.get(code)
            if not basic:
                missing_shares += 1
                continue
            components[code] = {
                **basic,
                "name": member.get("name") if member.get("name") and member.get("name") != code else basic.get("name"),
                "source": "TPEx官方櫃買指數成分股＋公司基本資料",
                "exact_membership": True,
            }
        if missing_shares:
            print(f"⚠️ TPEx 成分名冊有 {missing_shares} 檔找不到官方發行股數，已排除並記錄", flush=True)
    else:
        print("⚠️ TPEx 官方成分名冊不可用，本次以官方上櫃公司基本資料全集備援", flush=True)
        components.update(tpex_basic)
    return components


def _refresh_shares_background() -> None:
    """舊快取過期時背景更新；會員查詢先用舊資料，不被官方端點卡住。"""
    with _SHARES_REFRESH_LOCK:
        if _SHARES_REFRESHING[0]:
            return
        _SHARES_REFRESHING[0] = True

    def worker() -> None:
        try:
            components = _fetch_components()
            if components:
                local_market_cache.set_state(SHARES_STATE_KEY, {"at": time.time(), "components": components})
                print(
                    f"📐 指數母體背景更新完成：上市 {sum(1 for v in components.values() if v.get('market') == 'twse'):,} 檔｜"
                    f"上櫃 {sum(1 for v in components.values() if v.get('market') == 'tpex'):,} 檔",
                    flush=True,
                )
        except Exception as exc:
            print(f"⚠️ 指數母體背景更新失敗，繼續沿用舊資料｜{tools.err_text(exc)}", flush=True)
        finally:
            with _SHARES_REFRESH_LOCK:
                _SHARES_REFRESHING[0] = False

    threading.Thread(target=worker, name="ace-index-components-refresh", daemon=True).start()


def component_universe(refresh: bool = False) -> Dict[str, Dict[str, Any]]:
    """指數成分母體（官方資料）；有舊快取時 stale-while-revalidate。"""
    state = local_market_cache.get_state(SHARES_STATE_KEY, {}) or {}
    fresh = False
    try:
        fresh = (time.time() - float(state.get("at", 0))) < SHARES_TTL_DAYS * 86400
    except (TypeError, ValueError):
        fresh = False
    old = dict(state.get("components") or {})
    if old and fresh and not refresh:
        return old
    if old and not refresh:
        _refresh_shares_background()
        return old
    try:
        components = _fetch_components()
    except Exception as exc:
        print(f"⚠️ 指數母體更新失敗，沿用舊資料｜{tools.err_text(exc)}", flush=True)
        return old
    if components:
        local_market_cache.set_state(SHARES_STATE_KEY, {"at": time.time(), "components": components})
        print(
            f"📐 指數母體已更新：上市 {sum(1 for v in components.values() if v.get('market') == 'twse'):,} 檔｜"
            f"上櫃 {sum(1 for v in components.values() if v.get('market') == 'tpex'):,} 檔",
            flush=True,
        )
    return components or old


def share_counts(refresh: bool = False) -> Dict[str, List[Any]]:
    """向後相容：{代號: [市場, 發行股數]}。"""
    return {code: [info.get("market"), info.get("shares")]
            for code, info in component_universe(refresh=refresh).items() if info.get("shares")}

def _roc_date_to_iso(value: Any) -> str:
    """1150921 / 115/09/21 / 20260921 -> 2026-09-21。"""
    text = str(value or "").strip().replace("/", "").replace("-", "")
    if not text.isdigit():
        return ""
    try:
        if len(text) == 7:
            return f"{int(text[:3]) + 1911:04d}-{text[3:5]}-{text[5:7]}"
        if len(text) == 8:
            return f"{int(text[:4]):04d}-{text[4:6]}-{text[6:8]}"
    except Exception:
        return ""
    return ""


def _first_value(row: Dict[str, Any], keys: Tuple[str, ...]) -> Any:
    for key in keys:
        if key in row and str(row.get(key) or "").strip() not in ("", "--", "---"):
            return row.get(key)
    return None


def _fetch_official_close_snapshot(market: str) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """收盤後直接抓交易所「最新交易日完整個股收盤快照」。

    這是 v17 修正的核心：不再依賴 local_market_cache 是否已把今天標成 confirmed。
    回傳 close/change/reference；Change 是交易所相對「今日開盤競價基準」的漲跌，遇除權息時
    比用昨日原始收盤價更適合拿來做當日指數貢獻分解。
    """
    session = tools.core().get_thread_session()
    if market == "twse":
        url, api_name = TWSE_CLOSE_URL, "TWSE-OpenAPI"
    elif market == "tpex":
        url, api_name = TPEX_CLOSE_URL, "TPEx-OpenAPI"
    else:
        raise ValueError(market)
    started = time.perf_counter()
    response = session.get(url, headers=HEADERS,
                           timeout=(min(3.0, SHARES_HTTP_TIMEOUT), max(8.0, SHARES_HTTP_TIMEOUT)))
    status = int(response.status_code)
    response.raise_for_status()
    rows = response.json() or []
    tools.record_api_event(api_name, status=status, latency=time.perf_counter() - started)

    out: Dict[str, Dict[str, Any]] = {}
    dates: Dict[str, int] = {}
    for row in rows:
        if market == "twse":
            code = str(_first_value(row, ("Code", "證券代號", "股票代號")) or "").strip()
            name = str(_first_value(row, ("Name", "證券名稱", "股票名稱")) or code).strip()
            close = _number(_first_value(row, ("ClosingPrice", "Close", "收盤價")))
            change = _number(_first_value(row, ("Change", "漲跌價差", "漲跌")))
            day = _roc_date_to_iso(_first_value(row, ("Date", "日期", "資料日期")))
        else:
            code = str(_first_value(row, ("SecuritiesCompanyCode", "Code", "SecuritiesCode", "證券代號", "股票代號", "代號")) or "").strip()
            name = str(_first_value(row, ("CompanyName", "CompanyAbbreviation", "Name", "證券名稱", "股票名稱", "名稱")) or code).strip()
            close = _number(_first_value(row, ("Close", "ClosingPrice", "收盤價", "收市")))
            change = _number(_first_value(row, ("Change", "ChangeAmount", "漲跌", "漲跌價差")))
            day = _roc_date_to_iso(_first_value(row, ("Date", "TradeDate", "資料日期", "日期")))
        if not (len(code) == 4 and code.isdigit()):
            continue
        if close <= 0:
            # 無成交／停牌不硬湊漲跌；後面可用同日 local cache 補，否則該檔不參與排名。
            continue
        reference = close - change
        if reference <= 0:
            reference = close
            change = 0.0
        out[code] = {
            "stock_code": code,
            "stock_name": name,
            "close": float(close),
            "change": float(change),
            "reference": float(reference),
            "change_pct": (float(change) / float(reference) * 100.0) if reference > 0 else 0.0,
            "date": day,
            "source": "official_close_snapshot",
        }
        if day:
            dates[day] = dates.get(day, 0) + 1
    data_date = max(dates.items(), key=lambda x: x[1])[0] if dates else ""
    print(f"📥 {INDEX_OF[market][1]} 官方收盤快照：rows={len(rows):,}｜股票={len(out):,}｜date={data_date or '-'}", flush=True)
    return out, data_date


def _fetch_official_index_close(market: str) -> Tuple[Optional[float], Optional[float], str]:
    """盤後用官方 OpenAPI 取得指數收盤與漲跌點數；失敗才退回既有日 K。"""
    session = tools.core().get_thread_session()
    try:
        if market == "twse":
            started = time.perf_counter()
            response = session.get(TWSE_INDEX_CLOSE_URL, headers=HEADERS,
                                   timeout=(min(3.0, SHARES_HTTP_TIMEOUT), max(8.0, SHARES_HTTP_TIMEOUT)))
            status = int(response.status_code)
            response.raise_for_status()
            rows = response.json() or []
            tools.record_api_event("TWSE-OpenAPI", status=status, latency=time.perf_counter() - started)
            for row in rows:
                name = str(row.get("指數") or "").strip()
                if name != "發行量加權股價指數":
                    continue
                close = _number(row.get("收盤指數"))
                amount = abs(_number(row.get("漲跌點數")))
                sign = str(row.get("漲跌") or row.get("漲跌(+/-)") or "").strip()
                delta = -amount if "-" in sign else amount
                day = _roc_date_to_iso(row.get("日期"))
                if close > 0:
                    return close - delta, close, day
        else:
            started = time.perf_counter()
            response = session.get(TPEX_INDEX_CLOSE_URL, headers=HEADERS,
                                   timeout=(min(3.0, SHARES_HTTP_TIMEOUT), max(8.0, SHARES_HTTP_TIMEOUT)))
            status = int(response.status_code)
            response.raise_for_status()
            rows = response.json() or []
            tools.record_api_event("TPEx-OpenAPI", status=status, latency=time.perf_counter() - started)
            # tpex_index 是歷史指數資料；不同公開頁面的 Change 欄位語意可能是百分比，
            # 因此不要拿 Change 當「點數」。直接用最新兩個交易日的 Close 相減最穩定。
            parsed = []
            for row in rows:
                close = _number(_first_value(row, ("Close", "ClosingIndex", "收市", "收盤指數", "收盤")))
                day = _roc_date_to_iso(_first_value(row, ("Date", "資料日期", "日期")))
                if close > 0 and day:
                    parsed.append((day, close))
            if parsed:
                by_day = {}
                for day, close in parsed:
                    by_day[day] = close
                days = sorted(by_day)
                if len(days) >= 2:
                    latest, previous = days[-1], days[-2]
                    return by_day[previous], by_day[latest], latest
    except Exception as exc:
        print(f"⚠️ {INDEX_OF[market][1]} 官方收盤指數端點失敗，改用既有日K｜{tools.err_text(exc)}", flush=True)
    return _index_prev_close(INDEX_OF[market][0])


def _index_prev_close(index_code: str) -> Tuple[Optional[float], Optional[float], str]:
    """備援：(昨收指數, 最新指數, 資料日)。盤中優先使用 MIS benchmark。"""
    try:
        bundle = tools._load_price_bundle(index_code)
    except Exception:
        return None, None, ""
    frame = bundle.get("df")
    if frame is None or len(frame) < 2:
        return None, None, ""
    closed = tools.closed_frame(bundle)
    prev = float(closed["Close"].iloc[-1]) if bundle.get("intraday") else float(closed["Close"].iloc[-2])
    now = float(frame["Close"].iloc[-1])
    return prev, now, str(frame.index[-1].date())


def _cache_bucket(market: str) -> Dict[str, Any]:
    bucket = _MIS_CACHE[market]
    if time.time() - float(bucket.get("at") or 0.0) > LIVE_CACHE_SECONDS:
        bucket = {"at": time.time(), "quotes": {}, "benchmark": {}}
        _MIS_CACHE[market] = bucket
    return bucket


def _fetch_mis_batch(market: str, codes: List[str], deadline: float) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """一次 MIS GET 抓一批股票；同時帶 benchmark，回傳 quotes + 指數昨收/現值。"""
    if not tools.stock_live_quotes() or not codes or time.monotonic() >= deadline:
        return {}, {}

    # 先看 20 秒共享快取。網路呼叫放在 lock 內，併發會員會等第一個人抓完後直接共用結果。
    wait = max(0.05, deadline - time.monotonic())
    acquired = _MIS_LOCK.acquire(timeout=wait)
    if not acquired:
        bucket = _cache_bucket(market)
        return {c: bucket["quotes"][c] for c in codes if c in bucket["quotes"]}, dict(bucket.get("benchmark") or {})
    try:
        bucket = _cache_bucket(market)
        missing = [c for c in codes if c not in bucket["quotes"]]
        if not missing:
            return {c: bucket["quotes"][c] for c in codes if c in bucket["quotes"]}, dict(bucket.get("benchmark") or {})
        remaining = deadline - time.monotonic()
        if remaining <= 0.15:
            return {c: bucket["quotes"][c] for c in codes if c in bucket["quotes"]}, dict(bucket.get("benchmark") or {})

        prefix = MIS_PREFIX[market]
        channels = [f"{prefix}_{code}.tw" for code in missing]
        # benchmark 只多十幾個字，順手一起拿，避免另外打一個指數 API。
        channels.append(MIS_BENCHMARK[market])
        timeout = min(LIVE_MIS_TIMEOUT, max(0.5, remaining))
        session = tools.core().get_thread_session()
        started = time.perf_counter()
        status = 0
        try:
            response = session.get(
                MIS_URL,
                params={"ex_ch": "|".join(channels), "json": "1", "delay": "0"},
                headers=MIS_HEADERS,
                timeout=(min(2.5, timeout), timeout),
            )
            status = int(response.status_code)
            response.raise_for_status()
            payload = response.json() or {}
        finally:
            try:
                tools.record_api_event("TWSE-MIS", status=status, latency=time.perf_counter() - started)
            except Exception:
                pass

        items = payload.get("msgArray") or []
        if len(items) > 1 and all(item.get("d") and not tools.mis_item_is_today(item) for item in items):
            bucket["benchmark"] = {"closed": True}      # 個股和指數都有回、日期卻全都不是今天＝今天沒開盤
        elif bucket["benchmark"].get("closed"):
            bucket["benchmark"] = {}                    # 剛開盤那幾秒的舊日期：已經有今天的報價，不可留著休市記號
        for item in items:
            channel = str(item.get("ch") or "")
            if not tools.mis_item_is_today(item):
                continue   # 前一交易日的報價不可當今天盤中
            if channel == MIS_BENCHMARK[market]:
                prev = _number(item.get("y"))
                current = _number(item.get("z")) or _number(item.get("o"))
                if prev > 0:
                    bucket["benchmark"] = {
                        "prev": prev,
                        "current": current if current > 0 else prev,
                        "time": str(item.get("t") or "")[:5],
                    }
                continue
            code = str(item.get("c") or "").strip()
            if not code:
                # 某些回應 c 為空，從 channel 回推代號。
                try:
                    code = channel.split("_", 1)[1].split(".", 1)[0]
                except Exception:
                    code = ""
            if not code:
                continue
            current = _number(item.get("z"))
            previous = _number(item.get("y"))
            if previous <= 0 or current <= 0:
                # 11-02：MIS 大多沒有成交價（z 是「-」），原本當成昨收，全部變成沒漲沒跌，貢獻榜整張是空的。沒價就不算有報價。
                continue
            bucket["quotes"][code] = {
                "close": current,
                "prev_close": previous,
                "change_pct": (current / previous - 1.0) * 100.0,
                "time": str(item.get("t") or "")[:5],
            }
        bucket["at"] = time.time()
        return {c: bucket["quotes"][c] for c in codes if c in bucket["quotes"]}, dict(bucket.get("benchmark") or {})
    finally:
        _MIS_LOCK.release()


def _live_stock_quotes(market: str, codes: List[str], deadline: float,
                       prefetched: Dict[str, Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """盤中個股價用奇摩（contribution 開始前已整批抓好，prefetched）。這批有回，沒回的股票就是今天沒成交，
    不再逐批打 MIS；整批都沒回才用 MIS 補。"""
    quotes = {c: {"close": q["price"], "prev_close": q.get("prev"), "source": "奇摩",
                  "limit_up": q.get("limit_up"), "limit_down": q.get("limit_down")}
              for c, q in ((c, prefetched.get(c)) for c in codes) if q and q.get("price")}
    if quotes:
        return quotes, {}
    mis, benchmark = _fetch_mis_batch(market, codes, deadline)
    return {code: dict(item, source="TWSE-MIS") for code, item in mis.items()}, benchmark


def _limit_state(row: Dict[str, Any]) -> str:
    """現價在漲跌停價上：limit_up／limit_down，其餘空字串。
    來源有漲跌停價（奇摩）就用來源的；沒有（官方收盤檔、MIS）用參考價 ±10% 依升降單位算。"""
    close, reference = float(row.get("close") or 0.0), float(row.get("prev_close") or 0.0)
    if close <= 0 or reference <= 0:
        return ""
    down, up = float(row.get("limit_down") or 0.0), float(row.get("limit_up") or 0.0)
    if down <= 0 or up <= 0:
        down, up = tools.limit_prices(reference)
    return "limit_up" if close >= up - 0.005 else "limit_down" if close <= down + 0.005 else ""


def _fugle_fallback(rows: List[Dict[str, Any]], market: str, deadline: float) -> int:
    """MIS 完全失敗才用舊的少量 Fugle 單股報價；硬時間上限，不逐檔掃市場。"""
    limit = LIVE_TOP_TWSE if market == "twse" else LIVE_TOP_TPEX
    ranked = sorted(rows, key=lambda r: -r["prev_value"])[:limit]
    today = tools.taipei_now().strftime("%Y/%m/%d")
    used = 0
    for row in ranked:
        if time.monotonic() >= deadline:
            break
        try:
            overview = tools.get_stock_overview(row["stock_code"])
        except Exception:
            continue
        if overview.get("data_date", today) != today:
            continue      # 前一個交易日的收盤，不是今天的報價
        close = tools._num(overview.get("close"))
        if close and close > 0:
            row["close"] = float(close)
            row["change_pct"] = (float(close) / row["prev_close"] - 1.0) * 100.0
            row["live_quote"] = True
            used += 1
    return used


def _rank_safety(rows: List[Dict[str, Any]], prev_index: float, top_n: int) -> Tuple[bool, bool, float]:
    """依未抓成分股的最大理論貢獻，判斷正／負 TOP N 是否已不可能被插隊。"""
    quoted = [r for r in rows if r.get("live_quote")]
    unquoted = [r for r in rows if not r.get("live_quote")]
    positives = sorted((r["points"] for r in quoted if r["points"] > 0), reverse=True)
    negatives = sorted((abs(r["points"]) for r in quoted if r["points"] < 0), reverse=True)
    if not unquoted:
        return True, True, 0.0
    max_weight = max((r["weight_pct"] for r in unquoted), default=0.0) / 100.0
    unseen_bound = prev_index * max_weight * (DAILY_LIMIT_PCT / 100.0)
    top_safe = len(positives) >= top_n and positives[top_n - 1] > unseen_bound
    bottom_safe = len(negatives) >= top_n and negatives[top_n - 1] > unseen_bound
    return top_safe, bottom_safe, unseen_bound


def _concentration_label(share: Optional[float]) -> str:
    if share is None:
        return "資料不足"
    if share >= 70:
        return "高度集中"
    if share >= 50:
        return "偏集中"
    return "較分散"


def contribution(market: str, live: bool, top: int = 5, *, deadline: Optional[float] = None) -> Dict[str, Any]:
    """單一市場的指數貢獻點數。

    v17 的盤後邏輯不再等本地 daily_bars 把當天標記 confirmed：
    直接用 TWSE / TPEx 官方「最新交易日完整收盤快照」的 close + change 做分解。
    這可避免「指數已是今天、個股卻仍停在上一交易日」造成整張貢獻榜失真。
    """
    if not tools.stock_live_quotes():
        live = False
    if market not in INDEX_OF:
        raise ValueError(f"unsupported market: {market}")
    index_code, index_name = INDEX_OF[market]
    components = component_universe()
    market_components = {code: info for code, info in components.items() if info.get("market") == market}
    codes = list(market_components)
    if not codes:
        raise tools.ToolDataError("沒有指數成分母體，無法計算指數貢獻")

    rows: List[Dict[str, Any]] = []
    data_date = ""
    prev_index: Optional[float] = None
    now_index: Optional[float] = None
    official_snapshot_used = False

    if not live:
        # 1) 盤後直接從交易所全市場收盤快照取「今日收盤與官方漲跌價差」。
        #    不依賴 local_market_cache 的 confirmed 狀態。
        official_quotes: Dict[str, Dict[str, Any]] = {}
        try:
            official_quotes, data_date = _fetch_official_close_snapshot(market)
        except Exception as exc:
            print(f"⚠️ {index_name} 官方完整收盤快照失敗，嘗試同日 local cache｜{type(exc).__name__}: {exc}", flush=True)

        # 2) 指數本身也優先用官方收盤端點，與個股快照同一個盤後語境。
        prev_index, now_index, index_date = _fetch_official_index_close(market)
        # TWSE 的 MI_INDEX OpenAPI 沒有日期欄位；用既有指數日K只補「日期」做交叉驗證，
        # 不拿它覆蓋官方收盤值。這可擋掉「指數已到今天，但個股快照仍是前一交易日」。
        # 一律以「指數日K的最新交易日」為對齊基準。只比對同一批快照自己的日期會漏掉
        # 「今天已收盤、但全市場收盤檔還沒發布」的情況，結果就會拿昨天的榜當今天用。
        try:
            _p, _n, bundle_date = _index_prev_close(index_code)
        except Exception:
            bundle_date = ""
        index_date = str(bundle_date or index_date or "")
        if not data_date:
            data_date = index_date
        if data_date and index_date and data_date != index_date:
            raise OfficialClosePending(
                f"{index_name} 最新交易日為 {index_date}，但全市場收盤資料只到 {data_date}；"
                f"今日官方收盤檔還沒發布，稍後再查才會是今天的貢獻榜"
            )

        # 官方快照至少應覆蓋數百檔；太小視為端點尚未完整更新。
        minimum_floor = 500 if market == "twse" else 300
        minimum_snapshot = min(minimum_floor, max(1, int(len(codes) * 0.50)))
        if len(official_quotes) >= minimum_snapshot:
            official_snapshot_used = True
        else:
            if official_quotes:
                print(f"⚠️ {index_name} 官方收盤快照僅 {len(official_quotes)} 檔，視為不完整", flush=True)
            official_quotes = {}

        local_changes = local_market_cache.latest_changes(codes) if not official_quotes else {}
        if not official_quotes and not data_date:
            # 僅備援：本地最新日期必須與指數日期一致，否則寧可報錯也不要拿前一日股票配今天指數。
            local_stats = local_market_cache.stats() or {}
            data_date = str(local_stats.get("last_day") or "")

        for code in codes:
            comp = market_components[code]
            shares = float(comp.get("shares") or 0.0)
            if shares <= 0:
                continue
            q = official_quotes.get(code)
            if q:
                close = float(q["close"])
                reference = float(q["reference"])
                change = float(q["change"])
                change_pct = float(q["change_pct"])
                quote_date = str(q.get("date") or data_date)
                name = str(q.get("stock_name") or comp.get("name") or code)
                source = "official_close_snapshot"
            else:
                q2 = local_changes.get(code) or {}
                quote_date = str(q2.get("date") or "")
                if not q2 or (data_date and quote_date != data_date):
                    continue
                close = float(q2.get("close") or 0.0)
                pct = tools._num(q2.get("change_pct"))
                if close <= 0 or pct is None or float(pct) <= -100:
                    continue
                reference = close / (1.0 + float(pct) / 100.0)
                change = close - reference
                change_pct = float(pct)
                name = str(comp.get("name") or code)
                source = "same_day_local_fallback"
            if close <= 0 or reference <= 0:
                continue
            rows.append({
                "stock_code": code,
                "stock_name": name,
                "prev_close": reference,          # 今日開盤競價基準/調整後參考價
                "reference_price": reference,
                "close": close,
                "price_change": change,
                "change_pct": change_pct,
                "shares": shares,
                "prev_value": reference * shares,
                "quote_date": quote_date,
                "live_quote": False,
                "price_source": source,
            })

        if not rows:
            raise tools.ToolDataError("交易所收盤快照尚未完整發布，且本地沒有同日資料")
        if data_date:
            wrong_dates = [r for r in rows if r.get("quote_date") and r.get("quote_date") != data_date]
            if wrong_dates:
                raise tools.ToolDataError(f"{index_name} 個股資料日期混用，拒絕計算")
        if prev_index is None or now_index is None:
            raise tools.ToolDataError("官方指數收盤資料不足，無法計算指數貢獻")

        # 官方公式：Index = Σ(P_i × Shares_i) / Base × 100。
        # 以官方收盤指數和今日成分股總發行市值反推 100/Base；每檔貢獻 = 今日官方漲跌價差 × 股數 × 100/Base。
        current_total_value = sum(float(r["close"]) * float(r["shares"]) for r in rows)
        if current_total_value <= 0:
            raise tools.ToolDataError("成分股收盤總市值不足")
        # 缺價成分股（沒成交、快照缺漏）仍在指數市值裡：用最近收盤計入分母（視為不漲不跌、貢獻 0），
        # 否則只用有價股票反推 100/Base 會把每檔貢獻點數一起放大。
        priced = {r["stock_code"] for r in rows}
        missing = [c for c in codes if float(market_components[c].get("shares") or 0.0) > 0 and c not in priced]
        missing_value, unpriced = 0.0, []
        if missing:
            last = local_market_cache.latest_changes(missing)
            for code in missing:
                px = tools._num((last.get(code) or {}).get("close"))
                if px and float(px) > 0:
                    missing_value += float(px) * float(market_components[code].get("shares") or 0.0)
                else:
                    unpriced.append(code)
        present_value = current_total_value
        current_total_value += missing_value
        close_cap_coverage = present_value / current_total_value * 100.0
        if missing:
            print(f"⚠️ {index_name} 收盤缺價 {len(missing)} 檔（以最近收盤計入市值 {len(missing) - len(unpriced)} 檔、"
                  f"查無價格 {len(unpriced)} 檔）｜市值涵蓋 {close_cap_coverage:.2f}%", flush=True)
        if unpriced and len(unpriced) > max(3, int(len(codes) * 0.01)):
            raise tools.ToolDataError(f"{index_name} 有 {len(unpriced)} 檔成分股查無任何價格，無法正確換算貢獻點數")
        if close_cap_coverage < 95.0:
            raise tools.ToolDataError(f"{index_name} 今天取得收盤價的成分股只占市值 {close_cap_coverage:.1f}%，"
                                      f"資料不足以計算貢獻榜；今日官方收盤檔還沒發布")
        factor = float(now_index) / current_total_value
        weight_base = current_total_value
        live_used = 0
        top_safe = bottom_safe = True
        unseen_bound = 0.0

        names: Dict[str, str] = {}
        try:
            names = tools.get_stock_name_map() or {}
        except Exception:
            names = {}
        for row in rows:
            raw_points = float(row["price_change"]) * float(row["shares"]) * factor
            row["points"] = round(raw_points, 2)
            row["weight_pct"] = round(float(row["close"]) * float(row["shares"]) / weight_base * 100.0, 2)
            row["change_pct"] = round(float(row["change_pct"]), 2)
            row["close"] = round(float(row["close"]), 2)
            if not row.get("stock_name") or row.get("stock_name") == row["stock_code"]:
                row["stock_name"] = names.get(row["stock_code"], row["stock_code"])

    else:
        # 11-03 Log：原本只收「本地底庫有日K」的成分股，測試版不同步行情，加權 1,000 多檔只剩 670 檔；
        # 缺的股票連市值都沒算進分母，換算係數被放大，每檔貢獻點數都偏大。
        # 改成所有成分股都進來：先整批抓奇摩，昨收以報價來源為準（今天還沒成交的也有昨收），本地日K只當備援。
        deadline = deadline or (time.monotonic() + LIVE_BUDGET_SECONDS)
        eligible = [c for c in codes if float(market_components[c].get("shares") or 0.0) > 0]
        changes = local_market_cache.latest_changes(eligible)

        def local_value(code: str) -> float:
            return float(tools._num((changes.get(code) or {}).get("close")) or 0.0) * float(market_components[code]["shares"])

        # 依昨日市值由大到小抓（本地沒有日K的排最後），時間不夠時先保住權值股
        eligible.sort(key=lambda c: -local_value(c))
        eligible = eligible[:LIVE_MAX_TWSE if market == "twse" else LIVE_MAX_TPEX]
        benchmark: Dict[str, Any] = {}
        try:
            _, benchmark = _fetch_mis_batch(market, eligible[:1], deadline)      # 指數昨收與現值先拿，整批抓完可能到時限
        except Exception as exc:
            print(f"⚠️ {index_name} MIS 指數基準略過｜{tools.err_text(exc)}", flush=True)
        if benchmark.get("closed"):
            raise MarketClosedToday(f"{index_name} 今天沒有盤中報價")
        yahoo: Dict[str, Dict[str, Any]] = {}
        yahoo_prev: Dict[str, float] = {}
        try:
            import yahoo_quotes
            yahoo = yahoo_quotes.prime(eligible, max(0.5, deadline - time.monotonic()), {c: market for c in eligible}) or {}
            yahoo_prev = yahoo_quotes.prev_closes(eligible)
        except Exception as exc:
            print(f"⚠️ {index_name} 奇摩整批報價略過｜{tools.err_text(exc)}", flush=True)

        total_prev_value = 0.0
        unpriced: List[str] = []
        for code in eligible:
            comp = market_components[code]
            shares = float(comp["shares"])
            local = changes.get(code) or {}
            prev_close = float(tools._num((yahoo.get(code) or {}).get("prev")) or yahoo_prev.get(code)
                               or tools._num(local.get("close")) or 0.0)
            if prev_close <= 0:
                unpriced.append(code)
                continue
            prev_value = prev_close * shares
            rows.append({
                "stock_code": code,
                "stock_name": str(comp.get("name") or code),
                "prev_close": prev_close,
                "reference_price": prev_close,
                "close": prev_close,
                "price_change": 0.0,
                "change_pct": 0.0,
                "shares": shares,
                "prev_value": prev_value,
                "quote_date": str(local.get("date") or ""),
                "live_quote": False,
                "price_source": "yahoo_prev_close" if code in yahoo or code in yahoo_prev else "local_prev_close",
            })
            total_prev_value += prev_value
        if not rows or total_prev_value <= 0:
            raise tools.ToolDataError("成分股昨收資料不足，無法計算盤中指數貢獻")
        # 11-03 程式碼檢查：查無昨收的股票不在分母裡，市值未知就無法估計少了多少；和收盤路徑同一個門檻，太多就不出榜
        if len(unpriced) > max(3, int(len(eligible) * 0.01)):
            raise tools.ToolDataError(f"{index_name} 有 {len(unpriced)} 檔成分股查無昨收，無法正確換算貢獻點數")

        live_used = 0
        top_safe = bottom_safe = False
        unseen_bound = 0.0
        missing_quotes: List[str] = []

        # 這裡只是套用已抓好的報價，不看時限：時間到了也要把抓到的算完（MIS 過時限會直接回空）
        for batch_start in range(0, len(rows), LIVE_BATCH_SIZE):
            batch = rows[batch_start:batch_start + LIVE_BATCH_SIZE]
            requested = [r["stock_code"] for r in batch]
            try:
                quotes, batch_benchmark = _live_stock_quotes(market, requested, deadline, yahoo)
            except Exception as exc:
                print(f"⚠️ {index_name} 批次報價失敗｜{tools.err_text(exc)}", flush=True)
                quotes, batch_benchmark = {}, {}
            if batch_benchmark:
                benchmark = batch_benchmark
            missing_quotes += [c for c in requested if c not in quotes]
            for row in batch:
                item = quotes.get(row["stock_code"])
                if not item:
                    continue
                current = tools._num(item.get("close"))
                if not current or current <= 0:
                    continue
                # 11-02：昨收以報價來源為準。收盤後本地底庫已有今天的 K 棒，「最新收盤」就是今天，
                # 拿它當昨收會讓每檔都沒漲沒跌（貢獻榜又是空的）；除權息的參考價也要跟來源一致。
                source_prev = tools._num(item.get("prev_close"))
                if source_prev and source_prev > 0:
                    new_value = float(source_prev) * row["shares"]
                    total_prev_value += new_value - row["prev_value"]
                    row["prev_close"], row["prev_value"] = float(source_prev), new_value
                row["close"] = float(current)
                row["limit_up"], row["limit_down"] = tools._num(item.get("limit_up")), tools._num(item.get("limit_down"))
                row["price_change"] = float(current) - row["prev_close"]
                row["change_pct"] = row["price_change"] / row["prev_close"] * 100.0
                row["live_quote"] = True
                row["price_source"] = str(item.get("source") or "TWSE-MIS")
                live_used += 1

        if benchmark.get("prev"):
            prev_index = float(benchmark["prev"])
            now_index = float(benchmark.get("current") or benchmark["prev"])
            data_date = tools.taipei_now().strftime("%Y-%m-%d")
        elif prev_index is None:
            prev_index, now_index, data_date = _index_prev_close(index_code)

        if prev_index:
            factor_tmp = float(prev_index) / total_prev_value
            for row in rows:
                row["weight_pct"] = row["prev_value"] / total_prev_value * 100.0
                row["points"] = row["price_change"] * row["shares"] * factor_tmp
            top_safe, bottom_safe, unseen_bound = _rank_safety(rows, float(prev_index), top)

        if live_used == 0 and time.monotonic() < deadline:
            live_used = _fugle_fallback(rows, market, deadline)
            for row in rows:
                if row.get("live_quote"):
                    row["price_change"] = float(row["close"]) - float(row["prev_close"])
        if live_used == 0 and data_date != tools.taipei_now().strftime("%Y-%m-%d"):
            raise MarketClosedToday(f"{index_name} 今天沒有盤中報價")      # 證交所連不上時的備援判斷：個股和指數都沒有今天的
        if prev_index is None:
            prev_index, now_index, data_date = _index_prev_close(index_code)
        if not prev_index:
            raise tools.ToolDataError("指數基準資料不足，無法計算盤中指數貢獻")

        factor = float(prev_index) / total_prev_value
        weight_base = total_prev_value
        names: Dict[str, str] = {}
        try:
            names = tools.get_stock_name_map() or {}
        except Exception:
            names = {}
        for row in rows:
            row["points"] = round(float(row["price_change"]) * float(row["shares"]) * factor, 2)
            row["weight_pct"] = round(row["prev_value"] / weight_base * 100.0, 2) if weight_base else 0.0
            row["change_pct"] = round(float(row["change_pct"]), 2)
            row["close"] = round(float(row["close"]), 2)
            if not row.get("stock_name") or row.get("stock_name") == row["stock_code"]:
                row["stock_name"] = names.get(row["stock_code"], row["stock_code"])
        local_prev = sum(1 for r in rows if r.get("price_source") == "local_prev_close")
        live_note = (f"母體={len(codes)}｜有昨收={len(rows)}（本地日K補 {local_prev}）｜"
                     f"查無昨收={len(unpriced)}{'：' + ','.join(unpriced[:12]) if unpriced else ''}｜"
                     f"有即時價={live_used}｜沒有即時價={len(missing_quotes)}"
                     f"{'（' + ','.join(missing_quotes[:12]) + '…）' if missing_quotes else ''}")

    evaluated = [r for r in rows if r.get("live_quote")] if live else list(rows)
    positives = sorted((r for r in evaluated if r["points"] > 0), key=lambda r: -r["points"])
    negatives = sorted((r for r in evaluated if r["points"] < 0), key=lambda r: r["points"])
    top_rows = positives[:top]
    bottom_rows = negatives[:top]
    for row in top_rows + bottom_rows:
        row["limit_state"] = _limit_state(row)
    keep = ("stock_code", "stock_name", "points", "change_pct", "close", "weight_pct", "limit_state")

    positive_total = sum(r["points"] for r in positives)
    negative_total = abs(sum(r["points"] for r in negatives))
    top_lift = sum(r["points"] for r in positives[:SUMMARY_TOP])
    top_drag = sum(r["points"] for r in negatives[:SUMMARY_TOP])
    positive_share = (top_lift / positive_total * 100.0) if positive_total > 0 else None
    negative_share = (abs(top_drag) / negative_total * 100.0) if negative_total > 0 else None

    if live:
        total_prev_value = sum(float(r["prev_value"]) for r in rows)
        covered_value = sum(float(r["prev_value"]) for r in evaluated)
        market_cap_coverage = covered_value / total_prev_value * 100.0 if total_prev_value > 0 else 0.0
    else:
        # 收盤快照的市值涵蓋率：有今日價格的成分股市值 ÷ 全部成分股市值（缺價股以最近收盤計）；
        # 同時另回 component_price_coverage_pct 讓 log 看檔數覆蓋。
        market_cap_coverage = close_cap_coverage if rows else 0.0

    # 11-03 程式碼檢查：查無任何價格的成分股不在分母裡、市值也不知道 → 涵蓋率無法確認，不能寫成 100%
    coverage_pct = None if unpriced else round(market_cap_coverage, 1)
    estimated_points = round(sum(r["points"] for r in evaluated), 2)
    index_points = round((float(now_index) - float(prev_index)), 2) if now_index is not None and prev_index is not None else None
    residual = round(index_points - estimated_points, 2) if index_points is not None else None
    # 11-03 程式碼檢查：盤中也核對個股合計和指數漲跌（收盤路徑差太多會拒絕）；盤中報價時間不一，只提醒、不擋
    residual_warning = bool(live and residual is not None and abs(residual) > max(25.0, abs(index_points or 0.0) * 0.20))
    if live:
        # 11-03：盤中也留對帳 Log；殘差大＝母體或股數有缺，點數會一起失真
        print(f"📊 {index_name} 盤中貢獻｜{live_note}｜指數={index_points if index_points is not None else '-'}"
              f"｜個股合計={estimated_points:+.2f}｜殘差={residual if residual is not None else '-'}"
              + ("｜⚠️ 殘差偏大，圖上與 AI 會註明估算可能偏差" if residual_warning else ""), flush=True)

    focus_share = positive_share if (index_points or 0) >= 0 else negative_share
    concentration = _concentration_label(focus_share)
    if live and not (top_safe and bottom_safe):
        concentration += "（盤中估算）"

    exact_membership = all(bool(market_components[c].get("exact_membership")) for c in codes if c in market_components)
    if market == "tpex" and exact_membership:
        universe_source = "TPEx官方櫃買指數成分股＋官方公司基本資料"
    elif market == "twse":
        universe_source = "TAIEX官方編製規則＋TWSE官方公司基本資料"
    else:
        universe_source = "TPEx官方公司基本資料備援"
    basis = "盤中估算" if live else "收盤"
    if not live and data_date and data_date != tools.taipei_now().strftime("%Y-%m-%d"):
        basis = f"{data_date[5:].replace('-', '/')} 收盤"      # 假日、週末、開盤前：標出是哪一天的收盤

    if not live:
        official_count = sum(1 for r in rows if r.get("price_source") == "official_close_snapshot")
        fallback_count = sum(1 for r in rows if r.get("price_source") == "same_day_local_fallback")
        print(
            f"📊 {index_name} 貢獻點數｜date={data_date or '-'}｜母體={len(codes)}｜有價格={len(rows)}｜"
            f"官方快照={official_count}｜同日備援={fallback_count}｜"
            f"指數={index_points:+.2f}｜個股合計={estimated_points:+.2f}｜殘差={residual:+.2f}｜{universe_source}",
            flush=True,
        )
        # 涵蓋率不足（例如只有 3 檔有價格）時，榜單毫無代表性，直接拒絕。
        if len(rows) < max(50, int(len(codes) * 0.7)):
            raise tools.ToolDataError(
                f"{index_name} 今天只取得 {len(rows)}/{len(codes)} 檔收盤價，資料不足以計算貢獻榜；"
                f"今日官方收盤檔還沒發布"
            )
        # 防呆：如果個股分解與官方指數相差到離譜，不回傳一張看起來很正式的錯圖。
        # 正常仍可能因停牌保留市值/成分異動/基值事件有小幅殘差，所以只擋極端異常。
        tolerance = max(25.0, abs(index_points or 0.0) * 0.20)
        if index_points is not None and abs(residual or 0.0) > tolerance:
            raise tools.ToolDataError(
                f"{index_name} 收盤貢獻分解未通過完整性檢查：官方指數 {index_points:+.2f} 點，"
                f"個股合計 {estimated_points:+.2f} 點，殘差 {residual:+.2f} 點"
            )

    return {
        "market": market,
        "index_name": index_name,
        "index_prev_close": round(float(prev_index), 2) if prev_index is not None else None,
        "index_now": round(float(now_index), 2) if now_index is not None else None,
        "index_points": index_points,
        # 11-04（測試版移植，/ace 管理員）：指數漲跌點數旁邊要寫漲跌幅；/ask 由 get_index_contribution 拿掉
        "index_change_pct": (round((float(now_index) / float(prev_index) - 1.0) * 100.0, 2)
                             if now_index is not None and prev_index and float(prev_index) > 0 else None),
        "estimated_points": estimated_points,
        "residual_points": residual,
        "basis": basis,
        "data_date": data_date,
        "components": len(codes),
        "components_evaluated": len(evaluated),
        "component_price_coverage_pct": round(len(rows) / len(codes) * 100.0, 1) if codes else 0.0,
        "live_quotes": live_used,
        "market_cap_coverage_pct": coverage_pct,
        "unpriced_components": len(unpriced),       # 查無任何價格、沒算進分母的成分股檔數
        "residual_warning": residual_warning,       # 盤中個股合計和指數漲跌差太多（只提醒）
        "top5_lift_points": round(top_lift, 2),
        "top5_drag_points": round(top_drag, 2),
        "top5_positive_share_pct": round(positive_share, 1) if positive_share is not None else None,
        "top5_negative_share_pct": round(negative_share, 1) if negative_share is not None else None,
        "concentration": concentration,
        "top5_positive_certified": bool(top_safe),
        "top5_negative_certified": bool(bottom_safe),
        "unseen_max_points_bound": round(unseen_bound, 2),
        "universe_source": universe_source,
        "exact_official_membership": bool(exact_membership),
        "official_close_snapshot": bool(official_snapshot_used),
        "top": [{k: r[k] for k in keep} for r in top_rows],
        "bottom": [{k: r[k] for k in keep} for r in bottom_rows],
    }


def report(live: Optional[bool] = None, top: int = 5, market: str = "") -> Dict[str, Any]:
    """加權與櫃買一起計算（market 指定就只算那一個）；盤中共享一個總時間預算，避免連線慢時拖垮問答。"""
    if not tools.stock_live_quotes():
        live = False
    if live is None:
        now = tools.taipei_now()
        live = now.weekday() < 5 and 9 * 60 <= now.hour * 60 + now.minute <= 13 * 60 + 35
    reasons: List[str] = []
    out: Dict[str, Any] = {"basis": "盤中估算" if live else "收盤精算", "markets": []}
    markets_order = (market,) if market in INDEX_OF else ("twse", "tpex")
    overall_deadline = time.monotonic() + LIVE_BUDGET_SECONDS * len(markets_order) if live else None
    can_estimate = tools.stock_live_quotes() and not live and PENDING_CLOSE_ESTIMATE
    official_pending = False

    def pending_estimate(name: str) -> Dict[str, Any]:
        row = contribution(name, live=True, top=top, deadline=time.monotonic() + LIVE_BUDGET_SECONDS)
        row["basis"] = "收盤暫定估算"
        row["concentration"] = str(row.get("concentration") or "").replace("盤中估算", "收盤暫定")
        row["pending_official_close"] = True
        print(f"ℹ️ {INDEX_OF[name][1]} 官方收盤檔未發布，改用即時報價估算今天的貢獻", flush=True)
        return row

    for idx, name in enumerate(markets_order):
        # 平分「剩餘」時間，保證加權不會把整個 budget 吃光而讓櫃買沒有即時榜單。
        if live and overall_deadline is not None:
            now_mono = time.monotonic()
            remaining = max(0.2, overall_deadline - now_mono)
            markets_left = len(markets_order) - idx
            market_deadline = now_mono + remaining / max(1, markets_left)
        else:
            market_deadline = None
        try:
            # 11-02 Log：加權已確認官方檔沒更新，櫃買還下載 40 秒才發現一樣不能用，AI 就沒時間寫了 → 直接估算
            out["markets"].append(pending_estimate(name) if official_pending
                                  else contribution(name, live=bool(live), top=top, deadline=market_deadline))
        except Exception as exc:
            if live and isinstance(exc, MarketClosedToday) and not out["markets"]:
                # 平日休市和週末一樣，改用最近一個交易日的收盤資料，不能標成「盤中估算」。
                # 已經有市場算出今天的即時榜＝今天有開盤，只是這個市場的報價沒抓到：只略過它，不可整張換成前一天
                return dict(report(live=False, top=top, market=market),
                            session_note="今天沒有盤中報價，以下是最近一個交易日的收盤資料，回答時要說明是哪一天")
            # 已收盤、但交易所當天的全市場收盤檔還沒發布時，改用即時報價估算今天的貢獻，
            # 而不是回頭拿前一個交易日的榜（那會變成昨天的答案）。
            if can_estimate and not official_pending:
                official_pending = isinstance(exc, OfficialClosePending)
                try:
                    out["markets"].append(pending_estimate(name))
                    continue
                except Exception as retry_exc:
                    exc = retry_exc
            reasons.append(str(exc))
            print(f"⚠️ {INDEX_OF[name][1]} 貢獻點數略過：{type(exc).__name__}: {exc}", flush=True)
    if not out["markets"]:
        # 把真正的原因帶給使用者（多半是「今天的收盤檔還沒發布」），不要只說算不出來。
        raise tools.ToolDataError(reasons[0] if reasons else "目前無法計算指數貢獻點數")
    if any(m.get("pending_official_close") for m in out["markets"]):
        out["basis"] = "收盤暫定估算"

    twse = next((m for m in out["markets"] if m.get("market") == "twse"), None)
    tpex = next((m for m in out["markets"] if m.get("market") == "tpex"), None)
    if twse:
        direction = "拉升" if (twse.get("index_points") or 0) >= 0 else "拖累"
        share = twse.get("top5_positive_share_pct") if direction == "拉升" else twse.get("top5_negative_share_pct")
        if share is not None:
            out["structure_summary"] = (
                f"加權指數前五大{direction}股占已涵蓋{'正' if direction == '拉升' else '負'}貢獻約 {share:.1f}%"
                f"，屬{twse.get('concentration', '')}。"
            )
        if tpex and twse.get("index_points") is not None and tpex.get("index_points") is not None:
            out["structure_summary"] = (out.get("structure_summary") or "") + (
                f" 加權 {twse['index_points']:+.2f} 點；櫃買 {tpex['index_points']:+.2f} 點。"
            )

    out["method_note"] = (
        "依交易所發行量加權公式計算：收盤後直接讀 TWSE / TPEx 官方全市場收盤快照的收盤價與漲跌價差，"
        "再以官方收盤指數與完整成分母體總發行市值換算每檔貢獻點數；"
        "櫃買優先使用官方公開成分股名冊，TAIEX 依官方編製要點與免費公開資料建立母體。"
        + ("官方收盤資料未發布前，改用即時報價估算所有成分股（市值涵蓋率寫在圖上），並標示收盤暫定。" if can_estimate
           # 正式版 /ask 沒開即時（11-03 先只給 /ace 管理員）：官方檔還沒出來就請使用者稍後再查
           else "此題只用收盤資料；官方收盤資料未發布時不以即時報價估算。")
    )
    return out
