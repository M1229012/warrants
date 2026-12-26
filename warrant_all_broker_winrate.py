# -*- coding: utf-8 -*-
"""
全分點權證勝率統計（所有分點同一套規則）

資料：FinMind 權證分點（2023-06-21 起），用一般 Sponsor 就能查的「一個分點、一天」，分批存檔、可續跑。
　　　全部分點 × 每一天要查太多次，所以分段查，能提早確定不合格的就不再往下查：
　　　(1) 全部分點抽查最近一年，剔除造市、隔日沖、很少大額買進的（只看買賣行為，不看賺賠）。
　　　(2) 剩下的「全部」查最近一年每一天，用同一套規則統計。
　　　(3) 最近一年表現通過的才一路往前查到 2023-06 驗證；另外隨機抽一組合格分點一起查，當前段期間的比較基準。
　　　　  沒通過 (2) 的在排除運氣時一律當成「看不出實力」，所以分段查只會更嚴，不會讓靠運氣的混進來。
　　　權證市價用整日股價表的成交金額 ÷ 成交量。
輸出：一份 Excel。不寫 Google Sheet，也不發送 Discord；紀錄檔只印筆數，不印分點成績。

統一規則（沒有任何分點例外）
1. 事件：同分點、同標的、同一天，認購權證「買進減賣出」淨額 ≥ 100 萬。
2. 一次交易：同分點同標的，事件相隔 5 個交易日內視為連續加碼，合併只算一次。
3. 成本與賣出：同一檔權證先買先賣；小額買進也排進順序，不會把賣小單誤算成賣大單。
4. 結算：每筆買進都只看兩個月。期間內賣掉的用實際賣價，沒賣完的用滿兩個月當時的市價；
   先到期的用到期結算。買進未滿兩個月的一律不算（包含已經賣掉的），避免只算到賣得快的。
5. 成本：所有分點都扣相同的手續費與證交稅。
6. 只算資料起始日之後上市的權證，因為更早上市的看不到完整買賣。
7. 過濾：發行商造市部位、隔日沖分點、次數不足的分點；次數少但單筆很大的另外列。
8. 比較基準：同一個月份其他合格分點的勝率，只在大多頭進場的分點不會因此佔便宜。
9. 入榜：最近一年和更早的前段期間都要贏過同期其他分點、都賺錢，而且排除運氣的可能。
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import numpy as np
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

SCRIPT_DIR = Path(__file__).resolve().parent
# 沿用均線歷史程式的下載、權證主檔與契約函式，但使用自己的快取資料夾，兩支程式互不影響。
os.environ["MA_HISTORY_CACHE_DIR"] = os.getenv(
    "ALL_BROKER_CACHE_DIR", str(SCRIPT_DIR / "warrant_cache" / "all_broker_winrate")
)
os.environ.setdefault("MOPS_IDENTITY_SEED_PATH", str(SCRIPT_DIR / "mops_warrant_identity_seed.csv.gz"))
# 每次執行都用最新的權證主檔，新上市的權證才對得到標的。
os.environ.setdefault("IDENTITY_INDEX_CACHE_HOURS", "12")
import warrant_broker_ma_history as base  # noqa: E402

PROGRAM_VERSION = "2.0.2"
START_DAY = base.FINMIND_DOCUMENTED_START

EVENT_MIN_AMOUNT = 1_000_000      # 單日淨買 ≥ 100 萬才算事件
MERGE_GAP_DAYS = 5                # 相隔 5 個交易日內的事件合併成一次交易
HORIZON_MONTHS = 2                # 每筆買進固定看兩個月
FEE_RATE = 0.001425               # 手續費，買賣各一次，不打折
TAX_RATE = 0.001                  # 權證賣出證交稅
PRICE_WINDOW_DAYS = 10            # 估價可往前找幾個交易日內的成交價

MIN_TRADES = 20                   # 進正式統計：最近一年至少幾次交易
MIN_TRADES_EARLY = 10             # 入榜：前段期間至少幾次
BIG_EVENT_AMOUNT = 5_000_000      # 次數不足但單筆中位數 ≥ 500 萬，另列「大額少量」
OVERNIGHT_SOLD_SHARE = 0.5        # 隔一個交易日就賣掉一半以上＝隔日沖交易
OVERNIGHT_BRANCH_RATE = 0.5       # 隔日沖交易占一半以上＝隔日沖分點
HQ_OWN_SHARE = 0.10               # 發行商總公司：自家權證占成交一成以上＝造市
MM_TOP_ISSUER_SHARE = 0.5         # 任何分點：單一發行商占一半以上，且
MM_WARRANTS_PER_DAY = 100         # 平均每天交易超過 100 檔權證＝造市
RECENT_MONTHS = 12                # 最近一年（實際多查兩個月，因為最後兩個月買的還不能算輸贏）
SCREEN_LUCK = 0.10                # 最近一年靠運氣的機率在一成以下，才值得往前驗證
CONTROL_BRANCHES = 25             # 隨機抽幾家合格分點，當前段期間的比較基準
HALFWAY_TRADES = 6                # 查完最近半年還不到 6 次的，整年很難滿 20 次，不再往下查
MAX_LUCK_RATE = 0.05              # 多重比較後，入榜名單中預期靠運氣的比例上限
MAX_MISSING_DAY_PCT = 1.0
MAX_UNMATCHED_AMOUNT_PCT = float(os.getenv("MAX_IDENTITY_UNMATCHED_PCT", "5"))

SURVEY_EVERY = 8                  # 抽查：最近一年每隔幾個交易日抽一天
SURVEY_SMALL_AMOUNT = 100_000     # 前 12 個抽查日，單日買同一檔股票從沒到 10 萬的就不再查
SURVEY_MIN_EVENTS = 1             # 抽查只要抽到 1 次大額買進，就查完整
MAX_BRANCHES = max(int(os.getenv("MAX_BRANCHES", "").strip() or "0"), 0)     # 0＝不限家數
MAX_LARGE_BRANCHES = 30           # 次數少、但曾單日買 500 萬以上的，最多再補幾家
CONTINUED = os.getenv("CONTINUATION_DEPTH", "0").strip() not in ("", "0")    # 自動接續的那幾輪
MARKET, SINGLE = "*", "$"         # 存檔時代替分點代號：整日市價、單一權證市價
WARRANT_CODE = re.compile(r"(0[3-9]|7[0-9])[0-9A-Z]{4}$")

SPONSOR_HOURLY_LIMIT = 6000       # FinMind Sponsor 每小時次數
RESERVE_NORMAL = 1000             # 留給其他流程的次數
RESERVE_BUSY = 3500               # 平日傍晚每天發圖的時段多留一些
BUSY_HOURS = (18, 22)
USAGE_CHECK_SECONDS = 60
QUOTA_PAUSE_SECONDS = 300         # 次數用完時全部暫停多久
QUOTA_PATIENCE_SECONDS = 90 * 60  # 暫停後一直沒恢復，多久就放棄
RETRY_SECONDS = 2
FLUSH_EVERY = 400                 # 每查幾次存檔一次
TAIPEI = timezone(timedelta(hours=8))
FLUSH_ROWS = 400_000
BRANCH_URL = f"{base.FINMIND_API_BASE}/taiwan_stock_warrant_trading_daily_report"
USAGE_URL = "https://api.web.finmindtrade.com/v2/user_info"

DOWNLOAD_WORKERS = max(int(os.getenv("DOWNLOAD_WORKERS", "4")), 1)
DOWNLOAD_CUTOFF_MINUTES = float(os.getenv("DOWNLOAD_CUTOFF_MINUTES", "0"))   # 0＝不限時
FORCE_REDOWNLOAD_DATES = os.getenv("FORCE_REDOWNLOAD_DATES", "").strip()
EXCEL_PASSWORD = os.getenv("WINRATE_EXCEL_PASSWORD", "")
REQUIRE_EXCEL_PASSWORD = os.getenv("REQUIRE_EXCEL_PASSWORD", "0").strip() in ("1", "true", "yes")
EXIT_CONTINUE = 75                # 還沒下載完，請用同一份快取再跑一次

PART_DIR = base.CACHE_ROOT / "branch_parts"
LAST_DAY_PATH = base.CACHE_ROOT / "last_day.txt"
DAILY_DIR = base.CACHE_ROOT.parent / "all_broker_daily_build"      # 每次重新整理，不需要保存
UNDERLYING_DIR = base.CACHE_ROOT / "underlying_close"
DAILY_COLUMNS = ["broker", "code", "buy_qty", "sell_qty", "buy_amt", "sell_amt"]
ROW_COLUMNS = ["day", *DAILY_COLUMNS]
ASKED_COLUMNS = ["day", "broker", "count", "name", "invalid"]

# 權證名稱裡的發行商簡稱 → 該發行商總公司在分點資料裡的名稱
ISSUER_HEAD_OFFICES = {
    "元大": ("元大",), "凱基": ("凱基",), "群益": ("群益", "群益金鼎"), "國票": ("國票",),
    "統一": ("統一",), "永豐": ("永豐", "永豐金"), "元富": ("元富",), "富邦": ("富邦",),
    "國泰": ("國泰",), "中信": ("中信", "中國信託"), "兆豐": ("兆豐",), "台新": ("台新",),
    "第一": ("第一金",), "麥證": ("麥格理", "港商麥格理"), "康和": ("康和",), "新光": ("新光",),
    "玉山": ("玉山",), "華南": ("華南永昌",), "法興": ("法興", "法國興業", "港商法國興業"),
}


# ---------------------------------------------------------------- 逐分點下載
class StopDownload(RuntimeError):
    """再試也沒有用（權限、金鑰、連續失敗），立刻停止。"""


class TimeUp(Exception):
    """這一輪的時間用完，存檔後由下一輪接著查。"""


def broker_code(value: Any) -> str:
    """分點代號有分大小寫：9A9g 是永豐金內湖、9A9G 是永豐金天母，絕對不能轉大小寫。"""
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in ("nan", "none") else text


class QuotaGate:
    """控制查詢速度。每天發圖的流程也用同一個帳號，一定要留額度給它。"""

    def __init__(self, deadline: float = 0.0):
        self.lock = threading.Lock()
        self.deadline = deadline
        self.limit = SPONSOR_HOURLY_LIMIT
        self.next_at = self.checked = 0.0

    def usage(self) -> Optional[int]:
        """目前已用次數，同時更新上限；查不到就回傳 None，改用固定速度。"""
        try:
            response = base.get_session().get(USAGE_URL, headers=base.finmind_headers(), timeout=(10, 20))
            data = response.json()
            used, limit = int(data["user_count"]), int(data["api_request_limit"])
        except Exception:
            return None
        self.limit = limit
        return used

    def allowance(self) -> int:
        now = datetime.now(TAIPEI)
        busy = now.weekday() < 5 and BUSY_HOURS[0] <= now.hour < BUSY_HOURS[1]
        return max(self.limit - (RESERVE_BUSY if busy else RESERVE_NORMAL), 60)

    def expired(self) -> bool:
        return bool(self.deadline) and time.monotonic() >= self.deadline

    def hold(self, until: float) -> None:
        while True:
            if self.expired():
                raise TimeUp()
            left = until - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 5))

    def wait(self) -> None:
        with self.lock:
            while time.monotonic() - self.checked >= USAGE_CHECK_SECONDS or not self.checked:
                used = self.usage()
                self.checked = time.monotonic()
                if used is not None and used >= self.allowance():
                    self.hold(self.checked + USAGE_CHECK_SECONDS)
            self.hold(self.next_at)
            self.next_at = time.monotonic() + 3600 / self.allowance()

    def back_off(self) -> None:
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic() + QUOTA_PAUSE_SECONDS)


def ask_branch(gate: QuotaGate, day: str, broker: str) -> list[dict[str, Any]]:
    """查一個分點一天的權證買賣；代號是 * 時查整日市價，$ 開頭時查單一權證到那天為止的市價。"""
    url, params = BRANCH_URL, {"securities_trader_id": broker, "date": day}
    if broker == MARKET:
        url, params = base.FINMIND_DATA_URL, {"dataset": "TaiwanStockPrice", "start_date": day}
    elif broker.startswith(SINGLE):
        url, params = base.FINMIND_DATA_URL, {"dataset": "TaiwanStockPrice", "data_id": broker[1:],
                                              "start_date": START_DAY, "end_date": day}
    reason = ""
    for attempt in range(3):
        if attempt:
            time.sleep(RETRY_SECONDS * 2 ** attempt)
        gate.wait()
        try:
            response = base.get_session().get(
                url, params=params, headers=base.finmind_headers(), timeout=(10, 120))
            status = response.status_code
            if status == 402:
                gate.back_off()
                raise base.FinMindQuotaExceeded("FinMind 每小時次數用完（HTTP 402）")
            if status >= 500 or status in (408, 429):
                reason = f"HTTP {status}"
                continue
            payload = response.json()
        except base.FinMindQuotaExceeded:
            raise
        except Exception as exc:
            reason = f"連線或內容錯誤（{type(exc).__name__}）"
            continue
        message = str(payload.get("msg", "") if isinstance(payload, dict) else payload)[:200]
        if status == 200 and isinstance(payload, dict) and isinstance(payload.get("data"), list) \
                and str(payload.get("status", 200)) == "200":
            return payload["data"]
        if status in (401, 403) or re.search(r"level|token|banned", message, re.I):
            raise StopDownload(f"FinMind 拒絕查詢（HTTP {status}）：{message}")
        raise RuntimeError(f"HTTP {status}：{message}")
    raise RuntimeError(f"重試 3 次仍失敗：{reason}")


def compact_rows(rows: Iterable[dict[str, Any]], day: str, broker: str) -> tuple[list[tuple], str, int]:
    """一個分點一天的各價位明細 → 每檔權證一列。回傳（資料, 分點名稱, 無效列數）。"""
    totals: dict[str, list[float]] = {}
    name, invalid = "", 0
    for row in rows:
        owner = broker_code(row.get("securities_trader_id"))
        if owner != broker:
            if owner.lower() == broker.lower():
                continue                     # 只差大小寫的另一個分點，不是這次要查的
            raise RuntimeError(f"要查 {broker}，卻收到 {owner} 的資料")
        if str(row.get("date", ""))[:10] != day:
            raise RuntimeError(f"要查 {day}，卻收到 {str(row.get('date', ''))[:10]} 的資料")
        name = name or str(row.get("securities_trader") or "").strip()
        code = base.normalize_code(row.get("stock_id"))
        try:
            price, buy, sell = float(row["price"]), float(row["buy"]), float(row["sell"])
        except (KeyError, TypeError, ValueError):
            invalid += 1
            continue
        if not (code and 0 < price < float("inf") and 0 <= buy < float("inf") and 0 <= sell < float("inf")
                and buy % 1 == 0 and sell % 1 == 0):
            invalid += 1
            continue
        if buy or sell:
            total = totals.setdefault(code, [0.0, 0.0, 0.0, 0.0])
            total[0] += buy
            total[1] += sell
            total[2] += price * buy
            total[3] += price * sell
    return [(day, broker, code, *(int(round(v)) for v in value)) for code, value in totals.items()], name, invalid


def compact_prices(rows: Iterable[dict[str, Any]], day: str, broker: str) -> tuple[list[tuple], str, int]:
    """股價表 → 每檔權證每天的成交量與成交金額，放在買進欄位；沒有成交的不存。"""
    found, invalid = [], 0
    for row in rows:
        code, when = base.normalize_code(row.get("stock_id")), str(row.get("date", ""))[:10]
        if broker == MARKET and when != day:
            raise RuntimeError(f"要查 {day} 的市價，卻收到 {when} 的資料")
        if not WARRANT_CODE.match(code):
            continue
        try:
            volume, money = int(row["Trading_Volume"]), int(row["Trading_money"])
        except (KeyError, TypeError, ValueError):
            invalid += 1
            continue
        if volume > 0 and money > 0:
            found.append((when, broker, code, volume, 0, money, 0))
    return found, "", invalid


class BranchStore:
    """查過的「日期＋分點」與買賣資料。分批存檔，中斷後可接續；同一組重查時以最新一批為準。"""

    def __init__(self) -> None:
        PART_DIR.mkdir(parents=True, exist_ok=True)
        self.asked: dict[tuple[str, str], tuple[int, int]] = {}      # (日期, 分點) → (第幾批, 幾檔權證)
        self.failed: dict[tuple[str, str], str] = {}
        self.names: dict[str, list[str]] = {}
        self.rows: list[tuple] = []
        self.pairs: list[tuple] = []
        self.invalid = self.added = 0
        numbers = [0]
        for path in sorted(PART_DIR.glob("*.asked.parquet")):
            number = int(path.name.split(".")[0])
            numbers.append(number)
            part = pd.read_parquet(path)
            for day, broker, count, name, invalid in part.itertuples(index=False, name=None):
                self.asked[(day, broker)] = (number, count)
                self.invalid += invalid
                self.remember(broker, name, day)
        self.number = max(numbers) + 1

    def remember(self, broker: str, name: str, day: str) -> None:
        """同一代號改名時，用最近一天的名稱。"""
        if name and (broker not in self.names or day >= self.names[broker][1]):
            self.names[broker] = [name, day]

    def add(self, day: str, broker: str, rows: list[tuple], name: str, invalid: int) -> None:
        self.rows += rows
        self.pairs.append((day, broker, len(rows), name, invalid))
        self.asked[(day, broker)] = (self.number, len(rows))
        self.failed.pop((day, broker), None)
        self.invalid += invalid
        self.remember(broker, name, day)
        self.added += 1
        if len(self.pairs) >= FLUSH_EVERY or len(self.rows) >= FLUSH_ROWS:
            self.flush()

    def flush(self) -> None:
        """先存資料、最後才存「查過」的紀錄；中途斷掉時那一批會重查，不會漏也不會重複。"""
        if not self.pairs:
            return
        for kind, data, columns in (("rows", self.rows, ROW_COLUMNS), ("asked", self.pairs, ASKED_COLUMNS)):
            path = PART_DIR / f"{self.number:06d}.{kind}.parquet"
            temp = path.with_name(path.name + ".tmp")
            frame = pd.DataFrame(data, columns=columns)
            numbers = [c for c in columns if c.endswith(("_qty", "_amt")) or c in ("count", "invalid")]
            frame.astype({c: "int64" if c in numbers else "str" for c in columns}).to_parquet(
                temp, index=False, compression="zstd")
            os.replace(temp, path)
        self.rows, self.pairs = [], []
        self.number += 1

    def count(self, day: str, broker: str) -> int:
        return self.asked.get((day, broker), (0, 0))[1]

    def load(self, brokers: Iterable[str], days: Iterable[str]) -> pd.DataFrame:
        self.flush()
        broker_type = pd.CategoricalDtype(sorted(set(brokers)))
        day_type = pd.CategoricalDtype(sorted(set(days)))
        latest = {pair: number for pair, (number, _) in self.asked.items()}
        frames = []
        for path in sorted(PART_DIR.glob("*.asked.parquet")):
            number = int(path.name.split(".")[0])
            part = pd.read_parquet(path.with_name(path.name.replace(".asked.", ".rows.")))
            stale = {(d, b) for d, b in pd.read_parquet(path, columns=["day", "broker"]).itertuples(index=False, name=None)
                     if latest[(d, b)] != number and not b.startswith(SINGLE)}
            if stale:
                part = part[np.array([pair not in stale for pair in zip(part["day"], part["broker"])], dtype=bool)]
            part = part[part["day"].isin(day_type.categories) & part["broker"].isin(broker_type.categories)]
            if len(part):
                frames.append(part.astype({"day": day_type, "broker": broker_type}))
        if not frames:
            return pd.DataFrame(columns=ROW_COLUMNS).astype({"day": day_type, "broker": broker_type})
        return pd.concat(frames, ignore_index=True)


def fetch_pairs(store: BranchStore, gate: QuotaGate, pairs: Iterable[tuple[str, str]], label: str) -> bool:
    """查完所有（日期, 分點）；時間到就回傳 False。單筆失敗會排到最後再查一次。"""
    queue = deque(pairs)
    total, done, streak = len(queue), 0, 0
    if not total:
        return True
    print(f"【下載】{label}：{total:,} 次查詢，約 {total / gate.allowance():.1f} 小時", flush=True)
    tries: Counter = Counter()
    last_success = time.monotonic()
    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        running: deque = deque()
        try:
            while queue or running:
                while queue and not gate.expired() and len(running) < DOWNLOAD_WORKERS * 2:
                    pair = queue.popleft()
                    running.append((pair, pool.submit(ask_branch, gate, *pair)))
                if not running:
                    break
                pair, future = running.popleft()
                try:
                    reader = compact_prices if pair[1][0] in (MARKET, SINGLE) else compact_rows
                    rows, name, invalid = reader(future.result(), *pair)
                except TimeUp:
                    queue.append(pair)
                    continue
                except base.FinMindQuotaExceeded as exc:
                    queue.append(pair)
                    if time.monotonic() - last_success > QUOTA_PATIENCE_SECONDS:
                        raise StopDownload(f"{exc}，等了很久仍沒有恢復") from None
                    continue
                except StopDownload:
                    raise
                except Exception as exc:
                    streak += not tries[pair]            # 補查的那次不算，否則零星失敗排在一起會被當成連續失敗
                    tries[pair] += 1
                    reason = str(exc)[:200]
                    print(f"  ❌ {pair[0]} {pair[1]}：{reason}", flush=True)
                    if streak >= 5:
                        raise StopDownload(f"連續 {streak} 次查詢失敗：{reason}") from None
                    if tries[pair] < 2:
                        queue.append(pair)
                    else:
                        store.failed[pair] = reason
                    continue
                store.add(*pair, rows, name, invalid)
                last_success, streak, done = time.monotonic(), 0, done + 1
                if done % 2000 == 0:
                    print(f"  進度 {done:,}/{total:,}", flush=True)
        finally:
            for _, waiting in running:
                waiting.cancel()
            store.flush()
    return not queue


def prepare_rows(frame: pd.DataFrame, contracts: pd.DataFrame, days: list[str]) -> pd.DataFrame:
    """替每一列補上「當時是哪一檔權證」與第幾個交易日；對不到的列去掉。"""
    order = {day: i for i, day in enumerate(days)}
    resolver = ContractResolver(contracts)
    parts = []
    for day, part in frame.groupby("day", observed=True):
        codes, values = pd.factorize(part["code"])
        lookup = resolver.lookup(str(day))
        contract = np.array([lookup.get(c, -1) for c in values], dtype=np.int64)[codes]
        parts.append(part.assign(contract=contract, day_no=order[str(day)])[contract >= 0])
    if not parts:
        return pd.DataFrame(columns=[*ROW_COLUMNS, "contract", "day_no"])
    return pd.concat(parts, ignore_index=True)


def buying_events(rows: pd.DataFrame, contracts: pd.DataFrame, names: dict[str, str], minimum: float) -> pd.DataFrame:
    """同分點、同股票、同一天的認購淨買，以及隔一個交易日賣掉的比例。這裡完全不看賺賠。"""
    columns = ["broker", "target", "day_no", "amount", "sold_next"]
    if rows.empty:
        return pd.DataFrame(columns=columns)
    contract = rows["contract"].to_numpy(dtype=np.int64)
    own = rows["broker"].astype(str).map({b: head_office_issuer(names.get(b, "")) for b in rows["broker"].unique()})
    usable = contracts["is_call"].to_numpy(dtype=bool)[contract] & ~(
        own.ne("").to_numpy() & (own.to_numpy() == contracts["issuer"].to_numpy(dtype=object)[contract]))
    net = pd.DataFrame({"broker": rows["broker"].astype(str), "contract": contract, "day_no": rows["day_no"],
                        "target": contracts["target"].to_numpy(dtype=object)[contract],
                        "qty": rows["buy_qty"] - rows["sell_qty"], "amt": rows["buy_amt"] - rows["sell_amt"],
                        "price": rows["buy_amt"] / rows["buy_qty"].where(rows["buy_qty"] > 0)})
    buys = net[usable]
    buys = buys.assign(amount=buys.groupby(["broker", "target", "day_no"])["amt"].transform("sum"))
    buys = buys[(buys["amount"] >= minimum) & (buys["qty"] > 0)]
    sells = net.loc[net["qty"] < 0, ["broker", "contract", "day_no", "qty"]].rename(columns={"qty": "next"})
    buys = buys.merge(sells.assign(day_no=sells["day_no"] - 1), on=["broker", "contract", "day_no"], how="left")
    buys["cost"] = buys["price"] * buys["qty"]
    buys["next"] = np.minimum(-buys["next"].fillna(0), buys["qty"]) / buys["qty"] * buys["cost"]
    events = buys.groupby(["broker", "target", "day_no"], as_index=False).agg(
        amount=("amount", "first"), cost=("cost", "sum"), sold=("next", "sum"))
    events["sold_next"] = events["sold"] / events["cost"]
    return events[columns]


def count_trades(events: pd.DataFrame) -> pd.Series:
    """相隔 5 個交易日內合併後，每個分點有幾次交易。"""
    work = events.sort_values(["broker", "target", "day_no"])
    same = (work["broker"].eq(work["broker"].shift()) & work["target"].eq(work["target"].shift())
            & (work["day_no"] - work["day_no"].shift() <= MERGE_GAP_DAYS))
    return work[~same].groupby("broker").size()


def screen_branches(rows: pd.DataFrame, events: pd.DataFrame, has_next: Callable[[str, int], bool],
                    contracts: pd.DataFrame, names: dict[str, str], note: str) -> dict[str, tuple[str, str]]:
    """只剔除「已經可以確定」的造市與隔日沖；門檻比正式規則嚴，不確定的一律留下來抓完整再判斷。"""
    found: dict[str, tuple[str, str]] = {}
    if rows.empty:
        return found
    brokers, broker_values = pd.factorize(rows["broker"].astype(str))
    issuers, issuer_values = pd.factorize(contracts["issuer"])
    width = len(issuer_values)
    turnover = np.bincount(brokers * width + issuers[rows["contract"].to_numpy(dtype=np.int64)],
                           weights=(rows["buy_amt"] + rows["sell_amt"]).to_numpy(dtype=float),
                           minlength=len(broker_values) * width).reshape(-1, width)
    active = rows.groupby(brokers)["day_no"].nunique().to_numpy()
    makers = classify_market_makers(
        {"issuers": issuer_values, "issuer_turnover": turnover,
         "warrants_per_day": np.bincount(brokers) / np.maximum(active, 1)},
        dict(enumerate(broker_values)), names, own_share=HQ_OWN_SHARE * 2, top_share=MM_TOP_ISSUER_SHARE * 1.2,
        per_day_limit=MM_WARRANTS_PER_DAY * 1.2)
    for number, reason in makers.items():
        found[broker_values[number]] = ("造市", f"{note}：{reason}")
    known = events[[has_next(b, d) for b, d in zip(events["broker"], events["day_no"])]] if len(events) else events
    for broker, part in known.groupby("broker"):
        fast = int((part["sold_next"] >= OVERNIGHT_SOLD_SHARE).sum())
        if broker not in found and wilson_low(fast, len(part)) > OVERNIGHT_BRANCH_RATE:
            found[broker] = ("隔日沖", f"{note}：{len(part)} 次買進有 {fast} 次隔天就賣掉一半以上")
    return found


def pick_branches(events: pd.DataFrame) -> list[str]:
    """最常大額買進的前幾名；買得少但曾單日買很大的另外補上，不讓「大額少量」被漏掉。"""
    table = events.groupby("broker")["amount"].agg(["size", "max", "sum"]).reset_index()
    often = table[table["size"] >= SURVEY_MIN_EVENTS].sort_values(
        ["size", "sum", "broker"], ascending=[False, False, True])["broker"].head(MAX_BRANCHES or len(table)).tolist()
    large = table[(table["max"] >= BIG_EVENT_AMOUNT) & ~table["broker"].isin(often)]
    return often + large.sort_values(["max", "broker"], ascending=[False, True])["broker"].head(MAX_LARGE_BRANCHES).tolist()


def is_published(gate: QuotaGate, day: str, offices: list[str]) -> bool:
    """發行商總公司幾乎每天都有交易；全部沒有資料代表那天還沒發布。"""
    since = time.monotonic()
    for code in offices:
        while True:
            try:
                if ask_branch(gate, day, code):
                    return True
                break
            except base.FinMindQuotaExceeded as exc:      # 下一次查詢會先暫停再試
                if time.monotonic() - since > QUOTA_PATIENCE_SECONDS:
                    raise StopDownload(f"{exc}，等了很久仍沒有恢復") from None
    return False


def make_fetch(store: BranchStore, gate: QuotaGate) -> Callable[[Iterable[tuple[str, str]], str], bool]:
    """只查還沒查過的；這一輪已經失敗兩次的留到下次再補。指定重抓的日期在這一輪重查一次。"""
    forced = {base.iso_date(x) for x in re.split(r"[,，\s]+", FORCE_REDOWNLOAD_DATES) if base.iso_date(x)}
    before = dict(store.asked)

    def fetch(pairs: Iterable[tuple[str, str]], label: str) -> bool:
        return fetch_pairs(store, gate, [p for p in dict.fromkeys(pairs) if p not in store.failed and (
            p not in store.asked or (p[0] in forced and store.asked[p] == before.get(p)))], label)

    return fetch


def survey_branches(store: BranchStore, fetch: Callable[..., bool], expected: list[str], recent: list[str],
                    traders: dict[str, str], contracts: pd.DataFrame) -> Optional[dict[str, Any]]:
    """第 1～4 步：市價、抽查、剔除造市與隔日沖，其餘查最近一年每一天。沒查完回傳 None。"""
    def load(brokers: Iterable[str], days: Iterable[str]) -> pd.DataFrame:
        return prepare_rows(store.load(brokers, days), contracts, expected)

    def has_next(broker: str, day_no: int) -> bool:
        return day_no + 1 < len(expected) and (expected[day_no + 1], broker) in store.asked

    # 1. 市價：整日股價表一天查一次。先試兩天，裡面沒有權證的話，最後改成逐檔權證查
    probe = [(expected[len(expected) // 2], MARKET), (expected[len(expected) // 3], MARKET)]
    try:
        if not fetch(probe, "1/5 測試整日市價"):
            return None
    except StopDownload as exc:
        print(f"  整日股價表不能用（{exc}），改成最後逐檔查。", flush=True)
    whole_day = any(store.count(*pair) for pair in probe)
    if whole_day and not fetch(((d, MARKET) for d in expected), "1/5 每天的權證市價"):
        return None

    # 2. 抽查：小額分點查 12 天就停，其他查 36 天左右。
    #    抽哪幾天從資料起始日固定數，以後重跑只要查新的日子，不會整批換掉
    start = expected.index(recent[0])
    survey = [d for i, d in enumerate(expected) if i >= start and i % SURVEY_EVERY == SURVEY_EVERY // 2]
    first = [d for i, d in enumerate(expected) if i >= start and i % (SURVEY_EVERY * 3) == SURVEY_EVERY // 2]
    if not fetch(((d, b) for d in first for b in traders), "2/5 全部分點抽查"):
        return None
    active = sorted(buying_events(load(traders, first), contracts, traders, SURVEY_SMALL_AMOUNT)["broker"].unique())
    if not fetch(((d, b) for d in survey for b in active), "2/5 有在買權證的分點加抽"):
        return None

    # 3. 抽到大額買進的，再看隔一個交易日有沒有賣掉
    events = buying_events(load(active, survey), contracts, traders, EVENT_MIN_AMOUNT)
    after = [(expected[d + 1], b) for b, d in zip(events["broker"], events["day_no"]) if d + 1 < len(expected)]
    if not fetch(after, "3/5 確認是不是隔日沖"):
        return None
    rows = load(active, sorted({*survey, *(d for d, _ in after)}))
    numbers = {expected.index(d) for d in survey}
    events = buying_events(rows, contracts, traders, EVENT_MIN_AMOUNT)
    events = events[events["day_no"].isin(numbers)]
    seen = set(events["broker"])
    dropped = screen_branches(rows[rows["day_no"].isin(numbers)], events, has_next, contracts, traders,
                              f"抽查 {len(survey)} 天")
    picked = pick_branches(events[~events["broker"].isin(dropped)])
    print(f"  全部 {len(traders):,} 家｜有在買權證 {len(active):,} 家｜抽到大額買進 {len(seen):,} 家"
          f"｜已確定造市或隔日沖 {len(dropped):,} 家｜進入下一步 {len(picked):,} 家", flush=True)

    # 4. 剩下的全部查最近一年；先查較近的一半，已經能確定隔日沖、造市或次數太少的就停
    half = recent[len(recent) // 2:]
    if not fetch(((d, b) for d in half for b in picked), f"4/5 {len(picked)} 家最近半年"):
        return None
    rows = load(picked, half)
    events = buying_events(rows, contracts, traders, EVENT_MIN_AMOUNT)
    found = screen_branches(rows, events, has_next, contracts, traders, "最近半年")
    trades, largest = count_trades(events), events.groupby("broker")["amount"].median()
    for broker in picked:
        if broker not in found and trades.get(broker, 0) < HALFWAY_TRADES and largest.get(broker, 0) < BIG_EVENT_AMOUNT:
            found[broker] = ("次數不足", f"最近半年只有 {trades.get(broker, 0)} 次大額買進")
    dropped.update(found)
    kept = [b for b in picked if b not in found]
    if not fetch(((d, b) for d in recent for b in kept), f"4/5 {len(kept)} 家再往前半年"):
        return None
    return {"survey": survey, "active": active, "picked": kept, "dropped": dropped, "whole_day": whole_day,
            "sampled": len(seen), "skipped": len(seen - set(dropped) - set(picked))}


def complete_branches(store: BranchStore, brokers: list[str], days: list[str]) -> list[str]:
    """缺的日期不超過 1% 的分點；太多分點不完整就停止。"""
    allowed = len(days) * MAX_MISSING_DAY_PCT / 100
    good = [b for b in brokers if sum((d, b) not in store.asked for d in days) <= allowed]
    if len(brokers) - len(good) > len(brokers) * 0.05:
        raise RuntimeError(f"有 {len(brokers) - len(good)} 家分點的資料不完整，不產出統計；再跑一次會補查")
    return good


def daily_path(day: str) -> Path:
    return DAILY_DIR / f"{day}.parquet"


def save_daily(frame: pd.DataFrame, day: str) -> None:
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    frame[DAILY_COLUMNS].to_parquet(daily_path(day), index=False, compression="zstd")


def build_daily(store: BranchStore, brokers: Iterable[str], days: list[str],
                full: Optional[set[str]] = None, split_day: str = "") -> None:
    """把分批資料整理成「每天一份」。有給 full 時，其他分點只放 split_day 之後的資料。"""
    for old in DAILY_DIR.glob("*.parquet"):
        old.unlink()
    frame = store.load(brokers, days)
    if full is not None:
        early = frame["day"].astype(str) < split_day
        frame = frame[~early | frame["broker"].astype(str).isin(full)]
    frame = frame.iloc[np.argsort(frame["day"].cat.codes.to_numpy(), kind="stable")]
    codes = frame["day"].cat.codes.to_numpy()
    for number, day in enumerate(frame["day"].cat.categories):
        part = frame.iloc[np.searchsorted(codes, number):np.searchsorted(codes, number, side="right")]
        save_daily(part.assign(broker=part["broker"].astype(object)), str(day))


def market_prices(store: BranchStore, gate: QuotaGate, lots: pd.DataFrame, contracts: pd.DataFrame,
                  days: list[str], last_day: str, whole_day: bool) -> np.ndarray:
    """沒賣完的權證每天的市場均價（成交金額 ÷ 成交量）。"""
    needed = np.unique(lots.loc[lots["left"] > 0, "contract"].to_numpy(dtype=np.int64))
    table = contracts.iloc[needed][["code", "list_date", "end_date"]].assign(contract=needed)
    if whole_day:
        frame = store.load([MARKET], days)
    else:
        pairs = [(last_day if end > last_day else end, SINGLE + code)
                 for code, end in zip(table["code"], table["end_date"])]
        if not fetch_pairs(store, gate, [p for p in dict.fromkeys(pairs) if p not in store.asked], "沒賣完的權證市價"):
            raise TimeUp()
        frame = store.load([p[1] for p in pairs], days)
    frame = frame[frame["code"].isin(set(table["code"]))].drop_duplicates(["day", "code"], keep="last")
    frame = frame.assign(day=frame["day"].astype(str)).merge(table, on="code")
    frame = frame[(frame["day"] >= frame["list_date"]) & (frame["day"] <= frame["end_date"])]
    order = {day: i for i, day in enumerate(days)}
    return np.column_stack([frame["contract"].to_numpy(dtype=float), frame["day"].map(order).to_numpy(dtype=float),
                            frame["buy_amt"].to_numpy(dtype=float) / frame["buy_qty"].to_numpy(dtype=float)])


# ---------------------------------------------------------------- 權證主檔
def issuer_of(name: str) -> str:
    match = re.search(r"(\D\D)[0-9A-Z]{2}[購售牛熊]\w*$", str(name or ""))
    return match.group(1) if match else ""


def merge_contract_rows(rows: Iterable[dict[str, Any]]) -> pd.DataFrame:
    """同代號、同標的且上市期間重疊的資料是同一檔權證，合併後才不會把同一筆部位拆成兩檔。"""
    merged: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda r: (r["code"], r["target"], r["list_date"], r["end_date"])):
        last = merged[-1] if merged else None
        if (last and last["code"] == row["code"] and last["target"] == row["target"]
                and row["list_date"] <= last["end_date"]):
            keep, other = (row, last) if row["official"] and not last["official"] else (last, row)
            combined = dict(keep)
            for key in ("ratio", "strike", "settlement"):
                if combined[key] is None:
                    combined[key] = other[key]
            if not combined["name"] or combined["name"] == combined["code"]:
                combined["name"] = other["name"]
            combined["target_name"] = combined["target_name"] or other["target_name"]
            if keep["official"] == other["official"]:
                combined["end_date"] = max(keep["end_date"], other["end_date"])
            combined["list_date"] = min(keep["list_date"], other["list_date"])
            merged[-1] = combined
        else:
            merged.append(dict(row))
    frame = pd.DataFrame(merged)
    frame["issuer"] = frame["name"].map(issuer_of)
    frame["is_call"] = frame["type"].str.contains("認購", na=False)
    return frame.reset_index(drop=True)


def build_contracts(identity_index: Any, contract_index: Any) -> pd.DataFrame:
    details: dict[tuple[str, str], Any] = {}
    for records in contract_index.by_code.values():
        for rec in records:
            key = (rec.code, rec.list_date)
            if key not in details or rec.source == "MOPS官方種子":
                details[key] = rec
    rows = []
    for rec in identity_index.records():
        if rec.status != "Matched" or not rec.target_code or rec.end_date < START_DAY:
            continue
        detail = details.get((rec.code, rec.list_date))
        settled = detail is not None and detail.settlement_record_found
        rows.append({
            "code": rec.code, "name": rec.name, "type": rec.warrant_type,
            "target": rec.target_code, "target_name": rec.target_name,
            "list_date": rec.list_date, "end_date": rec.end_date,
            "ratio": detail.exercise_ratio if detail else None,
            "strike": detail.fulfillment_price if detail else None,
            # 只有「查得到官方結算紀錄」才用；查不到不代表沒有價值，不可當成歸零。
            "settlement": base.warrant_cash_settlement_per_unit(detail) if settled else None,
            "official": bool(detail and detail.source == "MOPS官方種子"),
        })
    if not rows:
        raise RuntimeError("權證主檔是空的")
    return merge_contract_rows(rows)


class ContractResolver:
    """某天的權證代號 → 當時那一檔權證（代號會重複使用，一定要看日期）。"""

    def __init__(self, contracts: pd.DataFrame):
        self.codes = contracts["code"].to_numpy(dtype=object)
        self.targets = contracts["target"].to_numpy(dtype=object)
        self.listed = pd.to_datetime(contracts["list_date"]).to_numpy(dtype="datetime64[D]")
        self.ended = pd.to_datetime(contracts["end_date"]).to_numpy(dtype="datetime64[D]")

    def lookup(self, day: str) -> dict[str, int]:
        today = np.datetime64(day, "D")
        active = np.flatnonzero((self.listed <= today) & (today <= self.ended))
        count = Counter(self.codes[active])
        # 同一天同代號對到兩個標的時無法確定，寧可不算
        return {self.codes[i]: int(i) for i in active if count[self.codes[i]] == 1}


# ---------------------------------------------------------------- 事件與先買先賣
def head_office_issuer(name: str) -> str:
    """分點名稱就是發行商本身（沒有分公司名）時，回傳發行商簡稱。"""
    text = re.sub(r"(證券)?(股份有限公司)?$", "", re.sub(r"\s+", "", str(name or "")))
    if "-" in text:
        return ""
    for issuer, names in ISSUER_HEAD_OFFICES.items():
        if text in names:
            return issuer
    return ""


class DayReader:
    """把每日存檔轉成整數編號，供兩次掃描共用。"""

    def __init__(self, contracts: pd.DataFrame):
        self.resolver = ContractResolver(contracts)
        self.brokers: dict[str, int] = {}

    def read(self, day: str) -> tuple[pd.DataFrame, pd.DataFrame]:
        frame = pd.read_parquet(daily_path(day))
        lookup = self.resolver.lookup(day)
        codes, code_values = pd.factorize(frame["code"])
        contract = np.array([lookup.get(c, -1) for c in code_values], dtype=np.int64)[codes]
        ids, broker_values = pd.factorize(frame["broker"])
        broker = np.array([self.brokers.setdefault(b, len(self.brokers)) for b in broker_values],
                          dtype=np.int64)[ids]
        frame = frame.assign(broker_id=broker, contract=contract)
        return frame[contract >= 0], frame[contract < 0]


def collect_events(days: list[str], contracts: pd.DataFrame, names: dict[str, str],
                   starts: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """第一次掃描：找出所有事件，並累計各分點的成交結構與每日均價。"""
    reader = DayReader(contracts)
    is_call = contracts["is_call"].to_numpy(dtype=bool)
    targets, target_values = pd.factorize(contracts["target"])
    issuers, issuer_values = pd.factorize(contracts["issuer"])
    issuer_id = {name: i for i, name in enumerate(issuer_values) if name}      # 看不出發行商的不可當成自家權證
    listed = pd.to_datetime(contracts["list_date"]).to_numpy(dtype="datetime64[D]")
    lots, prices = [], []
    broker_slots, issuer_count = 20_000, len(issuer_values)      # 分點編號上限遠大於實際家數
    issuer_turnover = np.zeros(broker_slots * issuer_count)
    warrant_rows, active_days = np.zeros(broker_slots), np.zeros(broker_slots)
    total_amount = unmatched_amount = 0.0
    unmatched_pairs: set[tuple[str, str]] = set()
    too_old = 0
    for index, day in enumerate(days):
        frame, bad = reader.read(day)
        total_amount += float(frame["buy_amt"].sum() + bad["buy_amt"].sum())
        unmatched_amount += float(bad["buy_amt"].sum())
        big = bad[(bad["buy_amt"] - bad["sell_amt"]) >= EVENT_MIN_AMOUNT]
        unmatched_pairs.update((c, day) for c in big["code"].unique())

        contract = frame["contract"].to_numpy()
        broker = frame["broker_id"].to_numpy()
        buy_qty, sell_qty = frame["buy_qty"].to_numpy(), frame["sell_qty"].to_numpy()
        buy_amt, sell_amt = frame["buy_amt"].to_numpy(dtype=float), frame["sell_amt"].to_numpy(dtype=float)

        # 當日均價，用來替還沒賣完的部位估價；買賣兩邊都看，只有一邊的分點在名單裡也有價格
        by_contract = pd.DataFrame({"qty": buy_qty + sell_qty, "amt": buy_amt + sell_amt}).groupby(contract).sum()
        by_contract = by_contract[by_contract["qty"] > 0]
        prices.append(np.column_stack([
            by_contract.index.to_numpy(dtype=float), np.full(len(by_contract), index, dtype=float),
            by_contract["amt"].to_numpy(dtype=float) / by_contract["qty"].to_numpy(dtype=float)]))

        own_issuer = np.full(len(reader.brokers), -2, dtype=np.int64)
        for code, number in reader.brokers.items():
            own_issuer[number] = issuer_id.get(head_office_issuer(names.get(code, "")), -2)
        issuer_turnover += np.bincount(broker * issuer_count + issuers[contract], weights=buy_amt + sell_amt,
                                       minlength=len(issuer_turnover))
        rows_today = np.bincount(broker, minlength=broker_slots)
        warrant_rows += rows_today
        active_days += rows_today > 0

        # 認購權證；發行商總公司買賣自家權證是造市，不當成看多買進
        usable = is_call[contract] & (issuers[contract] != own_issuer[broker])
        part = pd.DataFrame({
            "broker": broker[usable], "target": targets[contract[usable]], "contract": contract[usable],
            "net_qty": (buy_qty - sell_qty)[usable], "net_amt": (buy_amt - sell_amt)[usable],
            "buy_qty": buy_qty[usable], "buy_amt": buy_amt[usable]})
        part["event_amt"] = part.groupby(["broker", "target"])["net_amt"].transform("sum")
        part = part[(part["event_amt"] >= EVENT_MIN_AMOUNT) & (part["net_qty"] > 0)]
        if (index + 1) % 100 == 0:
            print(f"  找事件：{index + 1:,}/{len(days):,} 天", flush=True)
        if part.empty:
            continue
        begins = np.array([(starts or {}).get(code, days[0]) for code in reader.brokers], dtype="datetime64[D]")
        old = listed[part["contract"].to_numpy()] < begins[part["broker"].to_numpy()]
        flagged = part.assign(old=old).groupby(["broker", "target"])["old"].transform("any")
        too_old += int(part.loc[flagged].drop_duplicates(["broker", "target"]).shape[0])
        part = part[~flagged]
        lots.append(pd.DataFrame({
            "day": index, "broker": part["broker"], "target": part["target"], "contract": part["contract"],
            "qty": part["net_qty"], "cost": part["buy_amt"] / part["buy_qty"] * part["net_qty"],
            "event_amt": part["event_amt"]}))
    columns = ["day", "broker", "target", "contract", "qty", "cost", "event_amt"]
    lot_frame = pd.concat(lots, ignore_index=True) if lots else pd.DataFrame(columns=columns)
    seen = range(len(reader.brokers))
    return {
        "reader": reader, "lots": lot_frame, "prices": np.concatenate(prices) if prices else np.zeros((0, 3)),
        "targets": target_values, "issuers": issuer_values, "issuer_turnover": issuer_turnover.reshape(broker_slots, issuer_count)[:len(seen)],
        "warrants_per_day": warrant_rows[:len(seen)] / np.maximum(active_days[:len(seen)], 1),
        "total_amount": total_amount, "unmatched_amount": unmatched_amount,
        "unmatched_pairs": unmatched_pairs, "too_old_events": too_old,
    }


def horizon_table(days: list[str]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """每個買進日 → 滿兩個月那天、當時最後一個交易日的位置、是否已滿。"""
    stamps = pd.to_datetime(pd.Series(days))
    limits = stamps + pd.DateOffset(months=HORIZON_MONTHS)
    ordinals = stamps.to_numpy(dtype="datetime64[D]")
    limit_days = limits.to_numpy(dtype="datetime64[D]")
    return limit_days, np.searchsorted(ordinals, limit_days, side="right") - 1, limit_days <= ordinals[-1]


def match_sales(days: list[str], collected: dict[str, Any]) -> tuple[pd.DataFrame, float]:
    """第二次掃描：同分點同權證先買先賣，算出每筆事件買進在兩個月內實際賣掉多少。"""
    lots = collected["lots"].reset_index(drop=True)
    reader: DayReader = collected["reader"]
    base_key = 10_000_000
    keys = lots["broker"].to_numpy(dtype=np.int64) * base_key + lots["contract"].to_numpy(dtype=np.int64)
    wanted = np.unique(keys)
    pieces = []
    for index, day in enumerate(days):
        frame, _ = reader.read(day)
        key = frame["broker_id"].to_numpy() * base_key + frame["contract"].to_numpy()
        position = np.minimum(np.searchsorted(wanted, key), max(len(wanted) - 1, 0))
        hit = wanted[position] == key if len(wanted) else np.zeros(len(key), dtype=bool)
        if hit.any():
            net = (frame["buy_qty"].to_numpy() - frame["sell_qty"].to_numpy())[hit]
            sell_qty = frame["sell_qty"].to_numpy(dtype=float)[hit]
            price = np.divide(frame["sell_amt"].to_numpy(dtype=float)[hit], sell_qty,
                              out=np.zeros(hit.sum()), where=sell_qty > 0)
            pieces.append(pd.DataFrame({"key": key[hit], "day": index, "net": net, "price": price}))
        if (index + 1) % 100 == 0:
            print(f"  配對賣出：{index + 1:,}/{len(days):,} 天", flush=True)

    _, horizon_index, _ = horizon_table(days)
    ordinals = np.array(days, dtype="datetime64[D]").astype(np.int64)
    qty = lots["qty"].to_numpy(dtype=float)
    lot_day = lots["day"].to_numpy(dtype=np.int64)
    sold = np.zeros(len(lots))
    revenue = np.zeros(len(lots))
    held = np.zeros(len(lots))
    next_day_sold = np.zeros(len(lots))
    lot_of = {(int(k), int(d)): i for i, (k, d) in enumerate(zip(keys, lot_day))}
    oversold = sold_total = 0.0
    if pieces:
        rows = pd.concat(pieces, ignore_index=True)
        rows = rows[rows["net"] != 0].sort_values(["key", "day"], kind="stable")
        current, queue = None, deque()
        for key, day, net, price in zip(rows["key"].tolist(), rows["day"].tolist(),
                                        rows["net"].tolist(), rows["price"].tolist()):
            if key != current:
                current, queue = key, deque()
            if net > 0:
                queue.append([day, net, lot_of.get((key, day), -1)])
                continue
            remaining = -net
            sold_total += remaining
            while remaining > 0 and queue:
                head = queue[0]
                used = min(remaining, head[1])
                lot = head[2]
                if lot >= 0 and day <= horizon_index[head[0]]:
                    sold[lot] += used
                    revenue[lot] += used * price
                    held[lot] += used * (ordinals[day] - ordinals[head[0]])
                    if day == head[0] + 1:
                        next_day_sold[lot] += used
                remaining -= used
                head[1] -= used
                if head[1] <= 0:
                    queue.popleft()
            oversold += remaining
    lots["sold"], lots["revenue"], lots["held"] = sold, revenue, held
    lots["next_day_sold"], lots["left"] = next_day_sold, qty - sold
    return lots, (oversold / sold_total * 100 if sold_total else 0.0)


# ---------------------------------------------------------------- 未賣完部位估價
class PriceBook:
    def __init__(self, prices: np.ndarray, day_count: int):
        self.day_count = day_count
        key = prices[:, 0].astype(np.int64) * day_count + prices[:, 1].astype(np.int64)
        order = np.argsort(key, kind="stable")
        self.key, self.price = key[order], prices[order, 2]

    def at_or_before(self, contract: int, day: int, window: int) -> Optional[tuple[float, int]]:
        position = int(np.searchsorted(self.key, contract * self.day_count + day, side="right")) - 1
        if position < 0 or self.key[position] < contract * self.day_count + max(day - window + 1, 0):
            return None
        return float(self.price[position]), int(self.key[position] % self.day_count)

    def after(self, contract: int, day: int) -> Optional[tuple[float, int]]:
        position = int(np.searchsorted(self.key, contract * self.day_count + day, side="right"))
        if position >= len(self.key) or self.key[position] >= (contract + 1) * self.day_count:
            return None
        return float(self.price[position]), int(self.key[position] % self.day_count)


def load_underlying_close(target: str, day: str) -> Optional[float]:
    """標的在某天（含）以前最近的收盤價；只在權證到期又沒有其他價格時使用。"""
    path = UNDERLYING_DIR / f"{re.sub(r'[^0-9A-Za-z]', '_', target)}.parquet"
    frame = pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=["date", "close"])
    if frame.empty or frame["date"].max() < day:
        try:
            fetched = base.fetch_dataset("TaiwanStockPrice", params={
                "data_id": target, "start_date": START_DAY, "end_date": datetime.now().strftime("%Y-%m-%d")})
        except Exception:
            return None
        frame = pd.DataFrame({"date": fetched["date"].map(base.iso_date),
                              "close": pd.to_numeric(fetched["close"], errors="coerce")})
        frame = frame[frame["close"] > 0].sort_values("date")
        base.atomic_write_parquet(frame, path)
    usable = frame[frame["date"] <= day]
    if usable.empty or (pd.Timestamp(day) - pd.Timestamp(usable["date"].iloc[-1])).days > 15:
        return None
    return float(usable["close"].iloc[-1])


def value_leftovers(lots: pd.DataFrame, days: list[str], contracts: pd.DataFrame, prices: np.ndarray,
                    close_loader: Callable[[str, str], Optional[float]]) -> pd.DataFrame:
    """替滿兩個月還沒賣完的部位估價。找不到任何可靠價格就標記，不猜、也不當成歸零。"""
    limit_days, horizon_index, matured = horizon_table(days)
    ordinals = np.array(days, dtype="datetime64[D]")
    ended = pd.to_datetime(contracts["end_date"]).to_numpy(dtype="datetime64[D]")
    settlement = pd.to_numeric(contracts["settlement"], errors="coerce").to_numpy(dtype=float)
    strike = pd.to_numeric(contracts["strike"], errors="coerce").to_numpy(dtype=float)
    ratio = pd.to_numeric(contracts["ratio"], errors="coerce").to_numpy(dtype=float)
    target = contracts["target"].to_numpy(dtype=object)
    end_text = contracts["end_date"].to_numpy(dtype=object)
    book = PriceBook(prices, len(days))
    sell_cost = 1 - FEE_RATE - TAX_RATE

    def at_expiry(contract: int) -> Optional[float]:
        if np.isfinite(settlement[contract]):
            return float(settlement[contract])          # 官方結算，已含結算稅
        last = int(np.searchsorted(ordinals, ended[contract], side="right")) - 1
        found = book.at_or_before(contract, last, PRICE_WINDOW_DAYS)
        if found:
            return found[0] * sell_cost
        if np.isfinite(strike[contract]) and np.isfinite(ratio[contract]) and ratio[contract] > 0:
            close = close_loader(str(target[contract]), str(end_text[contract]))
            if close is not None:
                return max(close - strike[contract], 0.0) * ratio[contract] * (1 - TAX_RATE)
        return None

    values = np.zeros(len(lots))
    methods = np.full(len(lots), "實際賣出", dtype=object)
    held = lots["held"].to_numpy(dtype=float).copy()
    columns = zip(lots["day"].tolist(), lots["contract"].tolist(), lots["left"].tolist())
    for i, (day, contract, left) in enumerate(columns):
        if left <= 0:
            continue
        if not matured[day]:
            methods[i] = "未滿兩個月"
            continue
        limit = limit_days[day]
        if ended[contract] < limit:
            unit, method, until = at_expiry(contract), "到期", ended[contract]
        else:
            until = limit
            found = book.at_or_before(contract, int(horizon_index[day]), PRICE_WINDOW_DAYS)
            found = found or book.after(contract, int(horizon_index[day]))
            if found:
                unit, method = found[0] * sell_cost, "兩個月市價"
            elif ended[contract] <= ordinals[-1]:
                unit, method = at_expiry(contract), "到期"
            else:
                unit, method = None, ""
        if unit is None:
            methods[i] = "無法估價"
            continue
        values[i], methods[i] = left * unit, method
        held[i] += left * float((until - ordinals[day]).astype(np.int64))
    return lots.assign(left_value=values, method=methods, held=held)


# ---------------------------------------------------------------- 交易與分點統計
def build_trades(lots: pd.DataFrame, days: list[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """買進明細 → 事件 → 合併連續加碼後的「一次交易」。"""
    _, _, matured = horizon_table(days)
    work = lots.assign(
        paid=lots["cost"] * (1 + FEE_RATE),
        got=lots["revenue"] * (1 - FEE_RATE - TAX_RATE) + lots["left_value"],
        unknown=lots["method"].eq("無法估價"),
        held_cost=lots["held"] / lots["qty"] * lots["cost"],
        next_cost=lots["next_day_sold"] / lots["qty"] * lots["cost"],
        left_cost=lots["left"] / lots["qty"] * lots["cost"])
    keys = ["broker", "target", "day"]
    events = work.groupby(keys, as_index=False, sort=True).agg(
        amount=("event_amt", "first"), cost=("cost", "sum"), paid=("paid", "sum"), got=("got", "sum"),
        unknown=("unknown", "any"), held_cost=("held_cost", "sum"), next_cost=("next_cost", "sum"),
        left_cost=("left_cost", "sum"))
    events["overnight"] = events["next_cost"] / events["cost"] >= OVERNIGHT_SOLD_SHARE
    events["has_next_day"] = events["day"] < len(days) - 1
    events["matured"] = matured[events["day"].to_numpy(dtype=np.int64)]
    same = (events["broker"].eq(events["broker"].shift()) & events["target"].eq(events["target"].shift())
            & (events["day"] - events["day"].shift() <= MERGE_GAP_DAYS))
    events["trade"] = (~same).cumsum()
    trades = events.groupby("trade", as_index=False).agg(
        broker=("broker", "first"), target=("target", "first"), start=("day", "first"), last=("day", "last"),
        buys=("day", "size"), cost=("cost", "sum"), paid=("paid", "sum"), got=("got", "sum"),
        unknown=("unknown", "any"), matured=("matured", "all"), held_cost=("held_cost", "sum"),
        left_cost=("left_cost", "sum"))
    trades["ret"] = trades["got"] / trades["paid"] - 1
    trades["win"] = trades["ret"] > 0
    trades["days"] = trades["held_cost"] / trades["cost"]
    trades["left_share"] = trades["left_cost"] / trades["cost"]
    trades["month"] = [days[i][:7] for i in trades["start"]]
    return events, trades


def wilson_low(wins: int, total: int, z: float = 1.96) -> float:
    if total <= 0:
        return 0.0
    rate = wins / total
    centre = rate + z * z / (2 * total)
    spread = z * np.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))
    return float((centre - spread) / (1 + z * z / total))


def luck_probability(expected: np.ndarray, wins: int) -> float:
    """如果只有同期全體的水準，拿到這麼多勝場（或更多）的機率。"""
    distribution = np.array([1.0])
    for rate in expected:
        distribution = np.convolve(distribution, [1 - rate, rate])
    return float(min(max(distribution[wins:].sum(), 0.0), 1.0))


def adjust_for_many(values: np.ndarray) -> np.ndarray:
    """同時比較很多分點時的修正（Benjamini–Hochberg）。"""
    count = len(values)
    if not count:
        return values
    order = np.argsort(values)
    adjusted = values[order] * count / np.arange(1, count + 1)
    adjusted = np.minimum.accumulate(adjusted[::-1])[::-1]
    result = np.empty(count)
    result[order] = np.minimum(adjusted, 1.0)
    return result


def classify_market_makers(collected: dict[str, Any], codes: dict[int, str], names: dict[str, str],
                           own_share: float = HQ_OWN_SHARE, top_share: float = MM_TOP_ISSUER_SHARE,
                           per_day_limit: float = MM_WARRANTS_PER_DAY) -> dict[int, str]:
    issuer_values = list(collected["issuers"])
    reasons = {}
    for number, table in enumerate(collected["issuer_turnover"]):
        total = table.sum()
        if total <= 0:
            continue
        own = head_office_issuer(names.get(codes[number], ""))
        if own and own in issuer_values:
            share = table[issuer_values.index(own)] / total
            if share >= own_share:
                reasons[number] = f"發行商總公司，自家權證占成交 {share:.0%}"
                continue
        known = np.array([bool(name) for name in issuer_values])
        top = float(np.where(known, table, 0).max() / total)
        per_day = collected["warrants_per_day"][number]
        if top >= top_share and per_day >= per_day_limit:
            reasons[number] = f"造市：單一發行商占成交 {top:.0%}，平均每天 {per_day:.0f} 檔"
    return reasons


def summarize_brokers(events: pd.DataFrame, trades: pd.DataFrame, days: list[str], codes: dict[int, str],
                      names: dict[str, str], market_makers: dict[int, str], target_labels: Callable[[int], str],
                      split_day: str = "", qualified: Optional[set[str]] = None,
                      early_pool: Optional[set[str]] = None) -> tuple[pd.DataFrame, dict[str, Any]]:
    """每個分點一列。比較基準只用合格分點；split_day 之前只有 early_pool 那組隨機分點能當基準。"""
    checked = events[events["has_next_day"]]
    overnight_rate = checked.groupby("broker")["overnight"].mean()
    median_amount = events.groupby("broker")["amount"].median()
    mean_amount = events.groupby("broker")["amount"].mean()
    overnight_branches = set(overnight_rate[overnight_rate >= OVERNIGHT_BRANCH_RATE].index)

    settled = trades[trades["matured"] & ~trades["unknown"]].copy()
    if qualified is None:
        times = settled.groupby("broker").size()
        members = set(times[times >= MIN_TRADES].index) - set(market_makers) - overnight_branches
    else:
        members = {number for number, code in codes.items() if code in qualified}
    in_pool = settled["broker"].isin(members)
    if early_pool is not None:
        started = np.array([days[i] for i in settled["start"]])
        in_pool &= (started >= split_day) | settled["broker"].map(codes).isin(early_pool)
    pool = settled[in_pool]
    month_total = pool.groupby("month")["win"].agg(["size", "sum"])
    own = pool.groupby(["broker", "month"])["win"].agg(["size", "sum"])
    overall_size, overall_wins = len(pool), int(pool["win"].sum())
    overall_own = pool.groupby("broker")["win"].agg(["size", "sum"])

    def expected_rates(broker: int, months: Iterable[str]) -> np.ndarray:
        """同月份「其他」分點的勝率，不含自己。"""
        rates = {}
        for month in set(months):
            size, wins = month_total.loc[month] if month in month_total.index else (0, 0)
            own_size, own_wins = own.loc[(broker, month)] if (broker, month) in own.index else (0, 0)
            others = size - own_size
            if others >= 30:
                rates[month] = (wins - own_wins) / others
            else:
                all_size, all_wins = (overall_own.loc[broker] if broker in overall_own.index else (0, 0))
                rest = overall_size - all_size
                rates[month] = (overall_wins - all_wins) / rest if rest > 0 else 0.5
        return np.array([rates[m] for m in months], dtype=float)

    _, _, matured = horizon_table(days)
    last_matured = days[int(np.flatnonzero(matured)[-1])] if matured.any() else days[0]
    recent_start = split_day or days[0]
    unsettled = trades[trades["matured"] & trades["unknown"]].groupby("broker").size()

    rows = []
    for broker in sorted(events["broker"].unique()):
        group = settled[settled["broker"] == broker]
        total, wins = len(group), int(group["win"].sum())
        row: dict[str, Any] = {
            "broker": int(broker), "code": codes[broker], "name": names.get(codes[broker], codes[broker]),
            "trades": total, "wins": wins, "win_rate": wins / total if total else None,
            "wilson": wilson_low(wins, total), "overnight": float(overnight_rate.get(broker, 0.0)),
            "amount_mean": float(mean_amount[broker]), "amount_median": float(median_amount[broker]),
            "unknown": int(unsettled.get(broker, 0)),
        }
        if total:
            expected = expected_rates(broker, group["month"].tolist())
            gains, losses = group.loc[group["ret"] > 0, "ret"], group.loc[group["ret"] <= 0, "ret"]
            recent = np.array([days[i] >= recent_start for i in group["start"]])
            win = group["win"].to_numpy(dtype=bool)
            row.update({
                "expected": float(expected.mean()), "excess": wins / total - float(expected.mean()),
                "luck": luck_probability(expected, wins),
                "ret_mean": float(group["ret"].mean()), "ret_median": float(group["ret"].median()),
                "ret_weighted": float(group["got"].sum() / group["paid"].sum() - 1),
                "payoff": (float(gains.mean() / abs(losses.mean()))
                           if len(gains) and len(losses) and losses.mean() < 0 else None),
                "gain_mean": float(gains.mean()) if len(gains) else None,
                "loss_mean": float(losses.mean()) if len(losses) else None,
                "days_mean": float(group["days"].mean()), "days_median": float(group["days"].median()),
                "left_rate": float((group["left_share"] > 0.1).mean()),
                "targets": int(group["target"].nunique()),
                "top_targets": "、".join(target_labels(t) for t in
                                        group.groupby("target")["cost"].sum().nlargest(3).index),
            })
            for label, mask in (("early", ~recent), ("recent", recent)):
                count = int(mask.sum())
                part = group[mask]
                row[f"{label}_trades"] = count
                row[f"{label}_rate"] = float(win[mask].mean()) if count else None
                row[f"{label}_excess"] = float(win[mask].mean() - expected[mask].mean()) if count else None
                row[f"{label}_ret"] = float(part["got"].sum() / part["paid"].sum() - 1) if count else None
        if broker in market_makers:
            row["status"], row["reason"] = "造市", market_makers[broker]
        elif broker in overnight_branches:
            row["status"], row["reason"] = "隔日沖", f"{row['overnight']:.0%} 的買進隔天就賣掉一半以上"
        elif total >= MIN_TRADES:
            row["status"], row["reason"] = "合格", ""
        elif row["amount_median"] >= BIG_EVENT_AMOUNT:
            row["status"], row["reason"] = "大額少量", f"只有 {total} 次，但單筆中位數 {row['amount_median'] / 1e4:,.0f} 萬"
        else:
            row["status"], row["reason"] = "次數不足", f"只有 {total} 次（需 {MIN_TRADES} 次）"
        rows.append(row)
    table = pd.DataFrame(rows)
    if table.empty:
        raise RuntimeError("沒有任何事件，無法統計")
    info = {"recent_start": recent_start, "last_matured": last_matured, "pool_trades": overall_size,
            "pool_rate": overall_wins / overall_size if overall_size else 0.0,
            "unknown_trades": int(unsettled.sum()), "settled_trades": len(settled)}
    return table, info


def choose_finalists(table: pd.DataFrame) -> tuple[list[str], list[str]]:
    """最近一年通過的分點，以及隨機抽出、和表現完全無關的比較組。沒通過的原因寫回 reason。"""
    good = table[table["status"] == "合格"]
    finalists = []
    for i, row in good.iterrows():
        missing = []
        if row["excess"] <= 0:
            missing.append("最近一年勝率沒贏過同期其他分點")
        if row["ret_weighted"] <= 0:
            missing.append("最近一年整體虧錢")
        if row["luck"] > SCREEN_LUCK:
            missing.append("最近一年看不出不是運氣")
        table.at[i, "reason"] = "；".join(missing)
        if not missing:
            finalists.append(row["code"])
    # 用代號算出的固定亂數排序：和表現無關，而且以後重跑大多還是同一批，不必重查
    shuffled = sorted(good["code"], key=lambda code: hashlib.sha256(code.encode()).hexdigest())
    return finalists, sorted(shuffled[:CONTROL_BRANCHES])


def judge_finalists(final: pd.DataFrame, qualified_count: int) -> pd.DataFrame:
    """兩段期間合計的運氣機率，和「所有合格分點」一起做多重比較；沒進到這一步的一律以 1 計。"""
    luck = np.ones(max(qualified_count, len(final)))
    luck[:len(final)] = final["luck"].fillna(1).to_numpy(dtype=float)
    final = final.assign(luck_adjusted=adjust_for_many(luck)[:len(final)]).reset_index(drop=True)
    for i, row in final.iterrows():
        missing = []
        if row.get("early_trades", 0) < MIN_TRADES_EARLY:
            missing.append(f"前段期間不到 {MIN_TRADES_EARLY} 次")
        for label, text in (("early", "前段期間"), ("recent", "最近一年")):
            if row.get(f"{label}_trades", 0) > 0:
                if row[f"{label}_excess"] <= 0:
                    missing.append(f"{text}勝率沒贏過同期其他分點")
                if row[f"{label}_ret"] <= 0:
                    missing.append(f"{text}整體虧錢")
        if row["status"] in ("造市", "隔日沖"):
            missing.append(f"兩段合計屬於{row['status']}")
        if row["luck_adjusted"] > MAX_LUCK_RATE:
            missing.append("無法排除運氣")
        final.at[i, "reason"] = "；".join(missing)
        final.at[i, "status"] = "合格" if missing else "入榜"
    return final


# ---------------------------------------------------------------- Excel
PERCENT, NUMBER, ONE = "0.0%", "#,##0", "0.0"
MAIN_COLUMNS: list[tuple[str, str, Optional[str], int]] = [
    ("分點", "name", None, 18), ("代號", "code", None, 8), ("勝率", "win_rate", PERCENT, 8),
    ("交易次數", "trades", NUMBER, 9), ("同期其他分點", "expected", PERCENT, 13), ("高出多少", "excess", PERCENT, 10),
    ("保守勝率", "wilson", PERCENT, 10), ("平均報酬", "ret_mean", PERCENT, 10), ("報酬中位數", "ret_median", PERCENT, 11),
    ("整體報酬", "ret_weighted", PERCENT, 10), ("平均賺", "gain_mean", PERCENT, 9), ("平均賠", "loss_mean", PERCENT, 9),
    ("賺賠比", "payoff", "0.00", 8), ("平均持有天數", "days_mean", ONE, 13), ("持有天數中位", "days_median", ONE, 13),
    ("滿兩個月沒賣完", "left_rate", PERCENT, 15), ("隔日沖比例", "overnight", PERCENT, 11),
    ("平均單筆(萬)", "amount_mean", "wan", 13), ("單筆中位(萬)", "amount_median", "wan", 13),
    ("前段期間勝率", "early_rate", PERCENT, 11), ("前段期間次數", "early_trades", NUMBER, 11),
    ("最近一年勝率", "recent_rate", PERCENT, 13), ("最近一年次數", "recent_trades", NUMBER, 13),
    ("買過幾檔股票", "targets", NUMBER, 13), ("買最多的股票", "top_targets", None, 30),
]


def write_sheet(book: Workbook, title: str, columns: list[tuple[str, str, Optional[str], int]],
                rows: list[dict[str, Any]], empty_text: str = "") -> None:
    sheet = book.create_sheet(title)
    line = Side(style="thin", color="D0D7E2")
    for number, (label, _, _, width) in enumerate(columns, start=1):
        cell = sheet.cell(1, number, label)
        cell.font = Font(name="Microsoft JhengHei", bold=True, color="1D2B44")
        cell.fill = PatternFill("solid", fgColor="E8EDF4")
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = Border(bottom=line)
        sheet.column_dimensions[get_column_letter(number)].width = width
    for index, row in enumerate(rows, start=2):
        for number, (_, key, style, _) in enumerate(columns, start=1):
            value = row.get(key)
            if value is None or (isinstance(value, float) and not np.isfinite(value)):
                value = None
            elif isinstance(value, np.generic):
                value = value.item()
            if style == "wan" and value is not None:
                value = value / 10_000
            cell = sheet.cell(index, number, value)
            cell.font = Font(name="Microsoft JhengHei")
            if style:
                cell.number_format = NUMBER if style == "wan" else style
    if not rows and empty_text:
        sheet.cell(2, 1, empty_text).font = Font(name="Microsoft JhengHei")
    sheet.freeze_panes = "C2" if columns[0][0] == "名次" or len(columns) > 12 else "A2"
    if rows:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(rows) + 1}"


def write_excel(path: Path, first: dict[str, Any], final: dict[str, Any], days: list[str], notes: dict[str, Any],
                checks: list[tuple[str, str]], sample: bool = False) -> None:
    """first＝所有分點最近一年；final＝通過者兩段期間合計。"""
    table, info = first["table"], first["info"]

    def pick(source: pd.DataFrame, status: Iterable[str], order: list[str]) -> list[dict[str, Any]]:
        part = source[source["status"].isin(list(status))]
        return part.sort_values(order, ascending=False).to_dict("records") if len(part) else []

    listed = pick(final["table"], ["入榜"], ["wilson", "ret_weighted"])
    for number, row in enumerate(listed, start=1):
        row["rank"] = number
    verdict = {row["code"]: "入榜" if row["status"] == "入榜" else row["reason"] for _, row in final["table"].iterrows()}
    qualified = pick(table, ["合格"], ["wilson", "ret_weighted"])
    for row in qualified:
        row["result"] = verdict.get(row["code"], row["reason"] or "前段期間資料不完整，無法驗證")
    large = pick(table, ["大額少量"], ["amount_median"])
    for row in large:
        row["record"] = f"{row['wins']} 勝／{row['trades']} 次"
        row["note"] = "次數太少，只看買法" if row["trades"] < 10 else "次數偏少，僅供參考"
    filtered = sorted(pick(table, ["隔日沖", "造市", "次數不足"], ["trades"]) + notes["early"], key=lambda r: r["status"])
    count = Counter(table["status"]) + Counter(row["status"] for row in notes["early"])

    book = Workbook()
    book.remove(book.active)
    guide = book.create_sheet("說明")
    lines = [("全分點權證勝率統計" + ("（假資料範例，不是真實成績）" if sample else ""), ""), ("", "")]
    lines += [
        ("資料期間", f"最近一年：{info['recent_start']} ～ {info['last_matured']} 買進的（輸贏看到 {days[-1]}）；"
                     f"前段期間：{days[0]} 起，只用來驗證"),
        ("統計哪些分點", notes["coverage"]),
        ("最後兩個月", f"{info['last_matured']} 以後買的還沒滿兩個月，不算"),
        ("合格分點整體勝率", f"{info['pool_rate']:.1%}（最近一年 {info['pool_trades']:,} 次交易）"),
        ("結果", f"入榜 {len(listed)}｜合格 {len(qualified)}（含入榜）｜大額少量 {count['大額少量']}"
                 f"｜已過濾：隔日沖 {count['隔日沖']}、次數不足 {count['次數不足']}、造市 {count['造市']}"),
        ("", ""), ("統一規則", "所有分點完全相同，沒有例外"),
        ("什麼算一筆", f"同分點、同一檔股票、同一天，認購權證淨買 {EVENT_MIN_AMOUNT / 1e4:,.0f} 萬以上"),
        ("連續加碼", f"{MERGE_GAP_DAYS} 個交易日內又買同一檔股票，合併算一次交易"),
        ("怎麼算輸贏", f"每筆買進都只看 {HORIZON_MONTHS} 個月：賣掉的用實際賣價，沒賣完的用滿 {HORIZON_MONTHS} 個月當時市價，先到期的用到期價"),
        ("賣出怎麼對應", "同一檔權證先買的先賣，小額買進也排進順序"),
        ("交易成本", f"手續費買賣各 {FEE_RATE:.4%}、賣出稅 {TAX_RATE:.1%}，扣完大於 0 才算贏"),
        ("不算的權證", "在該分點資料起始日以前就上市的權證，因為看不到完整買賣"),
        ("", ""), ("過濾條件", ""),
        ("隔日沖", f"隔一個交易日就賣掉一半以上的買進，占全部買進 {OVERNIGHT_BRANCH_RATE:.0%} 以上 → 整個分點過濾"),
        ("次數不足", f"最近一年少於 {MIN_TRADES} 次交易"),
        ("大額少量", f"少於 {MIN_TRADES} 次，但單筆中位數 {BIG_EVENT_AMOUNT / 1e4:,.0f} 萬以上 → 保留在獨立分頁"),
        ("造市", f"發行商總公司自家權證占成交 {HQ_OWN_SHARE:.0%} 以上；或任何分點單一發行商占 {MM_TOP_ISSUER_SHARE:.0%} 以上且每天交易 {MM_WARRANTS_PER_DAY} 檔以上"),
        ("", ""), ("入榜條件", "全部都要符合"),
        ("1", f"最近一年至少 {MIN_TRADES} 次，前段期間至少 {MIN_TRADES_EARLY} 次"),
        ("2", "兩段期間的勝率都高於同月份的其他合格分點（前段期間和隨機抽出的合格分點比）"),
        ("3", "兩段期間各自整體都賺錢"),
        ("4", f"排除運氣：和所有合格分點一起比較後，名單裡預期靠運氣的比例不超過 {MAX_LUCK_RATE:.0%}"),
        ("", ""), ("欄位說明", ""),
        ("保守勝率", "考慮次數多寡後的勝率下限，次數越少扣越多；排名用這個"),
        ("賺賠比", "平均賺的幅度 ÷ 平均賠的幅度"),
        ("整體報酬", "全部投入金額加總後的報酬，買越多影響越大"),
        ("平均持有天數", f"日曆天；最多算到 {HORIZON_MONTHS} 個月"),
        ("排行榜的數字", "兩段期間合計；「合格分點」「大額少量」「已過濾」都是最近一年，所有分點期間相同"),
    ]
    for number, (label, text) in enumerate(lines, start=1):
        guide.cell(number, 1, label).font = Font(name="Microsoft JhengHei", bold=True, size=14 if number == 1 else 11)
        guide.cell(number, 2, text).font = Font(name="Microsoft JhengHei")
        guide.cell(number, 2).alignment = Alignment(wrap_text=True, vertical="top")
    guide.column_dimensions["A"].width = 20
    guide.column_dimensions["B"].width = 100

    write_sheet(book, "排行榜", [("名次", "rank", NUMBER, 6), *MAIN_COLUMNS], listed, "沒有分點通過全部條件")
    write_sheet(book, "合格分點", [*MAIN_COLUMNS[:7], ("結果", "result", None, 38), *MAIN_COLUMNS[7:]], qualified,
                "沒有分點達到最低次數")
    write_sheet(book, "大額少量", [
        ("分點", "name", None, 18), ("代號", "code", None, 8), ("單筆中位(萬)", "amount_median", "wan", 13),
        ("平均單筆(萬)", "amount_mean", "wan", 13), ("戰績", "record", None, 15), ("說明", "note", None, 22),
        ("平均報酬", "ret_mean", PERCENT, 10), ("整體報酬", "ret_weighted", PERCENT, 10), ("賺賠比", "payoff", "0.00", 8),
        ("平均持有天數", "days_mean", ONE, 13), ("隔日沖比例", "overnight", PERCENT, 11),
        ("買最多的股票", "top_targets", None, 30)], large, "沒有符合的分點")
    write_sheet(book, "已過濾", [
        ("分點", "name", None, 18), ("代號", "code", None, 8), ("原因", "status", None, 11), ("細節", "reason", None, 44),
        ("交易次數", "trades", NUMBER, 10), ("隔日沖比例", "overnight", PERCENT, 11),
        ("平均持有天數", "days_mean", ONE, 13), ("單筆中位(萬)", "amount_median", "wan", 13)], filtered)

    detail_rows = []
    for result, status in ((final, "入榜"), (first, "大額少量")):
        part, labels = result["table"], result["target_labels"]
        show = part[part["status"] == status].set_index("broker")["name"].to_dict() if len(part) else {}
        trades = result["trades"]
        for t in trades[trades["broker"].isin(show) & trades["matured"]].sort_values(["broker", "start"]).itertuples(index=False):
            detail_rows.append({
                "name": show[t.broker], "target": labels(t.target), "start": result["days"][t.start],
                "last": result["days"][t.last], "buys": t.buys, "cost": t.cost, "ret": None if t.unknown else t.ret,
                "result": "無法估價，未計入" if t.unknown else ("勝" if t.win else "敗"), "days": t.days, "left": t.left_share})
    write_sheet(book, "交易明細", [
        ("分點", "name", None, 18), ("股票", "target", None, 16), ("首次買進", "start", None, 12),
        ("最後加碼", "last", None, 12), ("買進天數", "buys", NUMBER, 9), ("投入(萬)", "cost", "wan", 11),
        ("報酬", "ret", PERCENT, 9), ("結果", "result", None, 16), ("持有天數", "days", ONE, 9),
        ("兩個月沒賣完", "left", PERCENT, 13)], detail_rows)
    write_sheet(book, "資料檢查", [("項目", "a", None, 30), ("內容", "b", None, 100)],
                [{"a": a, "b": b} for a, b in checks])
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.stem}.tmp.xlsx")
    try:
        book.save(temp)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def protect_excel(path: Path, password: str) -> None:
    """用密碼加密 Excel；加密後會解開比對一次，不一致就不留下任何檔案。"""
    import io
    plain = path.read_bytes()
    path.unlink()                        # 先移除未加密的檔案，後面任何一步失敗都不會留下
    import msoffcrypto
    locked = io.BytesIO()
    msoffcrypto.OfficeFile(io.BytesIO(plain)).encrypt(password, locked)
    check = msoffcrypto.OfficeFile(io.BytesIO(locked.getvalue()))
    opened = io.BytesIO()
    check.load_key(password=password)
    check.decrypt(opened)
    if not check.is_encrypted() or opened.getvalue() != plain:
        raise RuntimeError("Excel 加密後檢查不一致，已停止輸出")
    path.write_bytes(locked.getvalue())


# ---------------------------------------------------------------- 主流程
def analyse(days: list[str], contracts: pd.DataFrame, names: dict[str, str],
            close_loader: Callable[[str, str], Optional[float]],
            collected: Optional[dict[str, Any]] = None,
            price_loader: Optional[Callable[[pd.DataFrame], np.ndarray]] = None, **options: Any) -> dict[str, Any]:
    collected = collected or collect_events(days, contracts, names)
    lots, oversold_pct = match_sales(days, collected)
    prices = price_loader(lots) if price_loader else collected["prices"]
    lots = value_leftovers(lots, days, contracts, prices, close_loader)
    events, trades = build_trades(lots, days)
    codes = {number: code for code, number in collected["reader"].brokers.items()}
    market_makers = classify_market_makers(collected, codes, names)
    title = contracts.drop_duplicates("target").set_index("target")["target_name"].to_dict()
    target_values = collected["targets"]

    def target_labels(number: int) -> str:
        code = str(target_values[int(number)])
        return f"{code} {title.get(code) or ''}".strip()

    table, info = summarize_brokers(events, trades, days, codes, names, market_makers, target_labels, **options)
    info.update(oversold_pct=oversold_pct, lots=lots, methods=lots["method"].value_counts().to_dict())
    return {"table": table, "trades": trades, "events": events, "info": info, "collected": collected, "days": days,
            "target_labels": target_labels}


def main() -> int:
    if "--self-test" in sys.argv:
        run_self_tests()
        return 0
    if REQUIRE_EXCEL_PASSWORD and not EXCEL_PASSWORD:
        print("❌ 尚未設定 WINRATE_EXCEL_PASSWORD。這個 repo 是公開的，沒有密碼就不產出 Excel。", flush=True)
        return 1
    started = time.monotonic()
    deadline = started + DOWNLOAD_CUTOFF_MINUTES * 60 if DOWNLOAD_CUTOFF_MINUTES > 0 else 0.0
    base.ensure_directories()
    today = datetime.now(TAIPEI).strftime("%Y-%m-%d")
    gate = QuotaGate(deadline)
    if gate.usage() is None:
        print("⚠️ 查不到 FinMind 使用次數，改用固定速度。", flush=True)
    elif gate.limit < SPONSOR_HOURLY_LIMIT:
        raise StopDownload(f"這組 FinMind 金鑰每小時只能查 {gate.limit:,} 次，不是 Sponsor；"
                           "請確認 GitHub 設定的金鑰是付費帳號的，而且沒有過期")
    calendar = [d for d in base.trading_dates() if START_DAY <= d < today]      # 今天的資料可能還沒發布完
    info_frame = base.fetch_dataset("TaiwanSecuritiesTraderInfo", cache=True)
    traders = {broker_code(c): str(n or "").strip() for c, n in
               zip(info_frame["securities_trader_id"], info_frame["securities_trader"]) if broker_code(c)}
    store = BranchStore()
    try:
        return build_report(store, gate, calendar, traders, started)
    except TimeUp:
        if not store.added:
            raise StopDownload("這一輪沒有查到任何新資料，先停止，避免一直重跑") from None
        print(f"⏸️ 時間到，這一輪查了 {store.added:,} 次，都已存好；再跑一次會接著查。", flush=True)
        return EXIT_CONTINUE


def build_report(store: BranchStore, gate: QuotaGate, calendar: list[str], traders: dict[str, str], started: float) -> int:
    frozen = LAST_DAY_PATH.read_text(encoding="utf-8").strip() if CONTINUED and LAST_DAY_PATH.exists() else ""
    if frozen in calendar:                    # 自動接續時固定用同一個最後日期，才不會每輪換一批抽查日
        calendar = calendar[:calendar.index(frozen) + 1]
    else:
        offices = [code for code, name in traders.items() if head_office_issuer(name)]
        for _ in range(3):                    # 最後一天還沒發布就先不算
            if is_published(gate, calendar[-1], offices):
                break
            calendar.pop()
    if len(calendar) < 100:
        raise RuntimeError(f"只有 {len(calendar)} 個交易日，不夠統計")
    LAST_DAY_PATH.write_text(calendar[-1], encoding="utf-8")

    def months_back(months: int) -> str:
        return (pd.Timestamp(calendar[-1]) - pd.DateOffset(months=months)).strftime("%Y-%m-%d")

    split_day = next(d for d in calendar if d >= months_back(RECENT_MONTHS + HORIZON_MONTHS))
    days = calendar
    recent, early = [d for d in days if d >= split_day], [d for d in days if d < split_day]
    print("【權證主檔】", flush=True)
    contracts = build_contracts(base.build_warrant_identity_index(), base.build_warrant_contract_index())
    fetch = make_fetch(store, gate)
    plan = survey_branches(store, fetch, days, recent, traders, contracts)
    if plan is None:
        raise TimeUp()
    names = {**traders, **{code: value[0] for code, value in store.names.items()}}

    def calculate(period: list[str], collected: dict[str, Any], **options: Any) -> dict[str, Any]:
        return analyse(period, contracts, names, load_underlying_close, collected, lambda lots: market_prices(
            store, gate, lots, contracts, period, days[-1], plan["whole_day"]), **options)

    print("【統計最近一年】", flush=True)
    picked = complete_branches(store, plan["picked"], recent)
    if not picked:
        raise RuntimeError("沒有任何可以統計的分點")
    missing = [d for d in recent if not any(store.count(d, b) for b in picked)]
    if len(missing) / len(recent) * 100 > MAX_MISSING_DAY_PCT:
        raise RuntimeError(f"缺少 {len(missing)} 個交易日，超過 {MAX_MISSING_DAY_PCT:g}%，不產出統計：" + "、".join(missing[:20]))
    build_daily(store, picked, recent)
    collected = collect_events(recent, contracts, names)
    unmatched = collected["unmatched_amount"] / collected["total_amount"] * 100
    if unmatched > MAX_UNMATCHED_AMOUNT_PCT:
        raise RuntimeError(f"有 {unmatched:.2f}% 的成交金額對不到標的，超過 {MAX_UNMATCHED_AMOUNT_PCT:g}%，不產出統計")
    first = calculate(recent, collected)
    finalists, control = choose_finalists(first["table"])
    qualified = first["table"].loc[first["table"]["status"] == "合格", "code"].tolist()
    print(f"  合格 {len(qualified):,} 家｜最近一年通過、要往前驗證 {len(finalists):,} 家｜隨機比較組 {len(control):,} 家", flush=True)

    final: dict[str, Any] = {"table": first["table"].iloc[0:0], "trades": first["trades"].iloc[0:0],
                             "target_labels": first["target_labels"], "days": days}
    if finalists:
        full = sorted({*finalists, *control})
        if not fetch(((d, b) for d in early for b in full), f"5/5 {len(full)} 家前段期間"):
            raise TimeUp()
        full = complete_branches(store, full, early)
        print("【驗證前段期間】", flush=True)
        build_daily(store, qualified, days, set(full), split_day)
        starts = {code: days[0] if code in set(full) else split_day for code in qualified}
        final = calculate(days, collect_events(days, contracts, names, starts), split_day=split_day,
                          qualified=set(qualified), early_pool=set(control) & set(full))
        table = final["table"]
        final["table"] = judge_finalists(table[table["code"].isin(set(finalists) & set(full))], len(qualified))

    info = first["info"]
    notes = {
        "early": [{"name": names.get(code, code), "code": code, "status": status, "reason": reason}
                  for code, (status, reason) in plan["dropped"].items()],
        "coverage": f"先抽查全部 {len(traders):,} 家，剔除造市、隔日沖和很少大額買進的（只看買賣行為，不看賺賠）；"
                    f"剩下 {len(picked)} 家全部統計最近一年；通過的 {len(finalists)} 家再往前查到 {days[0]} 驗證",
    }
    checks = [
        ("抽查", f"最近一年抽 {len(plan['survey'])} 天｜全部 {len(traders):,} 家｜有在買權證 {len(plan['active']):,} 家"
                f"｜抽到大額買進 {plan['sampled']:,} 家"),
        ("有在買權證但沒有往下查", f"{len(plan['active']) - plan['sampled']:,} 家（{len(plan['survey'])} 天裡一次大額買進都沒抽到，"
                              f"一整年很難滿 {MIN_TRADES} 次）" + (f"；另有 {plan['skipped']:,} 家排在前 {MAX_BRANCHES} 名之後" if MAX_BRANCHES else "")),
        ("前段期間的比較基準", f"隨機抽 {len(control)} 家合格分點，和表現無關"),
        ("權證市價來源", "整日股價表" if plan["whole_day"] else "逐檔權證股價"),
        ("資料不完整而排除的分點", f"{len(plan['picked']) - len(picked)} 家"),
        ("缺少的交易日", "無" if not missing else f"{len(missing)} 天：" + "、".join(missing)),
        ("對不到標的的成交金額", f"{unmatched:.2f}%（大額買進 {len(collected['unmatched_pairs']):,} 組未計入）"),
        ("無效資料列", f"{store.invalid:,} 列已略過"),
        ("賣出多於已知買進", f"{info['oversold_pct']:.2f}%（資料起始日以前買的會算在這裡）"),
        ("太早上市而未計入", f"{collected['too_old_events']:,} 筆買進"),
        ("無法估價而未計入", f"{info['unknown_trades']:,} 次交易（已計入 {info['settled_trades']:,} 次）"),
        ("結算方式（買進明細筆數）", "、".join(f"{k} {v:,}" for k, v in info["methods"].items())),
        ("程式版本", PROGRAM_VERSION),
    ]
    path = base.OUTPUT_DIR / f"all_broker_winrate_{days[-1].replace('-', '')}.xlsx"
    write_excel(path, first, final, days, notes, checks)
    if EXCEL_PASSWORD:
        protect_excel(path, EXCEL_PASSWORD)
    counts = Counter(first["table"]["status"])
    print(f"✅ 完成｜{days[0]}～{days[-1]}｜入榜 {int((final['table']['status'] == '入榜').sum()) if len(final['table']) else 0}｜"
          + "｜".join(f"{k} {v}" for k, v in counts.items()) + f"｜{(time.monotonic() - started) / 60:.1f} 分鐘", flush=True)
    return 0


def run_self_tests() -> None:
    """用手算得出答案的小例子檢查規則；不連網、不碰正式快取。"""
    import tempfile
    global DAILY_DIR
    original = DAILY_DIR
    calendar = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=120)]

    def contract(code: str, name: str, end: str = "2024-12-31", listed: str = "2024-01-02", **extra: Any) -> dict:
        return {"code": code, "name": name, "type": "認購", "target": "2330", "target_name": "台積電",
                "list_date": listed, "end_date": end, "ratio": 0.1, "strike": 100.0, "settlement": None,
                "official": True, **extra}

    contracts = merge_contract_rows([
        contract("030001", "台積電凱基41購01"), contract("030002", "台積電元大41購02", end="2024-02-15", settlement=2.0),
        contract("030003", "台積電國票41購03", listed="2023-12-01"), contract("030004", "台積電統一41購04", end="2024-02-15"),
        contract("030005", "030005"),
    ])
    trades: dict[int, list[tuple[str, str, float, int, int]]] = defaultdict(list)
    # 9A9g 與 9A9G 只差大小寫，必須是兩個分點
    trades[2] += [("9A9g", "030001", 1.0, 1_000_000, 0), ("9A9G", "030001", 1.0, 2_000_000, 0)]
    trades[2] += [("LATE", "030001", 1.0, 500_000, 0)]
    trades[3] += [("LATE", "030001", 1.0, 1_000_000, 0)]
    trades[3] += [("9A9G", "030001", 2.0, 0, 1_500_000)]
    trades[4] += [("LATE", "030001", 3.0, 0, 500_000)]
    trades[7] += [("9A9g", "030001", 1.0, 1_000_000, 0)]        # 5 個交易日內：併入同一次交易
    trades[12] += [("9A9g", "030001", 1.5, 0, 2_000_000)]
    trades[2] += [("GONE", "030002", 1.0, 1_000_000, 0), ("ZERO", "030004", 1.0, 1_000_000, 0)]
    trades[2] += [("NONM", "030005", 1.0, 1_000_000, 0)]          # 權證名稱看不出發行商
    trades[2] += [("OLD1", "030003", 1.0, 1_000_000, 0)]
    trades[2] += [("DAYT", "030001", 1.0, 1_000_000, 1_000_000)]  # 當天買賣抵銷，不是事件
    trades[45] += [("BASE", "030001", 0.5, 1_000, 1_000)]
    trades[60] += [("BASE", "030001", 9.0, 1_000, 1_000)]
    try:
        with tempfile.TemporaryDirectory() as folder:
            DAILY_DIR = Path(folder)
            for index, day in enumerate(calendar):
                rows = trades.get(index) or [("BASE", "030001", 1.0, 1_000, 1_000)]
                merged: list[tuple] = []
                for broker in sorted({row[0] for row in rows}):
                    raw = [{"securities_trader_id": b, "securities_trader": b, "stock_id": c, "price": p,
                            "buy": q, "sell": s, "date": day} for b, c, p, q, s in rows if b.lower() == broker.lower()]
                    part, _, invalid = compact_rows(raw, day, broker)
                    assert invalid == 0
                    merged += part
                save_daily(pd.DataFrame(merged, columns=ROW_COLUMNS), day)
            result = analyse(calendar, contracts, {}, lambda target, day: 130.0)
    finally:
        DAILY_DIR = original
    table = result["table"].set_index("code")
    done = result["trades"].copy()
    done["code"] = done["broker"].map(result["table"].set_index("broker")["code"])
    done = done.set_index("code")
    cost, sale = 1 + FEE_RATE, 1 - FEE_RATE - TAX_RATE
    assert {"9A9g", "9A9G"} <= set(table.index), "分點代號大小寫被合併"
    assert len(done.loc[["9A9g"]]) == 1 and done.loc["9A9g", "buys"] == 2, "連續加碼沒有合併"
    assert np.isclose(done.loc["9A9g", "ret"], 1.5 * sale / cost - 1), "實際賣出報酬錯誤"
    # 隔天賣掉 3/4，剩 1/4 用滿兩個月（2024-03-03）前最後成交價 0.5 估價，不能用更晚的 9.0
    limit = int(np.searchsorted(calendar, "2024-03-03", side="right")) - 1
    price_at_limit = 1.0 if limit != 45 else 0.5
    want = (1_500_000 * 2 + 500_000 * price_at_limit) * sale / (2_000_000 * cost) - 1
    assert np.isclose(done.loc["9A9G", "ret"], want), "滿兩個月估價錯誤"
    assert table.loc["9A9G", "status"] == "隔日沖", "隔日沖沒有過濾"
    # 先買 50 萬（不到門檻）再買 100 萬：賣 50 萬股應先扣小額那筆，事件本身完全沒賣
    assert np.isclose(done.loc["LATE", "left_share"], 1.0), "小額買進沒有排進先買先賣"
    assert np.isclose(done.loc["GONE", "ret"], 2.0 / cost - 1), "官方到期結算錯誤"
    assert np.isclose(done.loc["ZERO", "ret"], 3.0 * (1 - TAX_RATE) / cost - 1), "沒有結算紀錄時不可當成歸零"
    assert "OLD1" not in table.index and "DAYT" not in table.index, "不該計入的買進被計入"
    assert table.loc["NONM", "status"] == "次數不足", "看不出發行商的權證被誤當造市"
    assert np.isclose(luck_probability(np.full(10, 0.5), 8), 56 / 1024), "運氣機率錯誤"
    assert np.allclose(adjust_for_many(np.array([0.01, 0.04, 0.03])), [0.03, 0.04, 0.04]), "多重比較修正錯誤"
    assert abs(wilson_low(70, 100) - 0.6042) < 0.001, "保守勝率錯誤"
    assert head_office_issuer("元大證券") == "元大" and not head_office_issuer("元大-南屯"), "總公司判斷錯誤"
    assert issuer_of("SGBR2X元大34售02") == "元大" and issuer_of("M31麥證29購01") == "麥證", "發行商判斷錯誤"
    print("✅ 自我檢查全部通過（16 項）", flush=True)


def run() -> int:
    """失敗時把原因放到 GitHub 執行頁最上面，不登入也看得到；只有錯誤原因，沒有分點成績。"""
    try:
        return main()
    except Exception as exc:
        reason = re.sub(r"\s+", " ", f"{exc}")[:300]
        if base.FINMIND_TOKEN:
            reason = reason.replace(base.FINMIND_TOKEN, "***")
        if os.getenv("GITHUB_ACTIONS") == "true":
            print(f"::error title=全分點勝率統計停止::{reason}", flush=True)
        else:
            print(f"❌ {reason}", flush=True)
        if isinstance(exc, StopDownload):
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(run())
