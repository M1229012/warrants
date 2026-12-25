# -*- coding: utf-8 -*-
"""
全分點權證勝率統計（所有分點同一套規則）

資料：FinMind 全市場權證分點日檔（2023-06-21 起），所有分點都保留，逐日存檔、可續跑。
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
8. 比較基準：同一個月份全體分點的勝率，只在大多頭進場的分點不會因此佔便宜。
9. 入榜：前段期間與最近一年都要贏過同期全體、都賺錢，而且排除運氣的可能。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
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

PROGRAM_VERSION = "1.0.0"
START_DAY = base.FINMIND_DOCUMENTED_START

EVENT_MIN_AMOUNT = 1_000_000      # 單日淨買 ≥ 100 萬才算事件
MERGE_GAP_DAYS = 5                # 相隔 5 個交易日內的事件合併成一次交易
HORIZON_MONTHS = 2                # 每筆買進固定看兩個月
FEE_RATE = 0.001425               # 手續費，買賣各一次，不打折
TAX_RATE = 0.001                  # 權證賣出證交稅
PRICE_WINDOW_DAYS = 10            # 估價可往前找幾個交易日內的成交價

MIN_TRADES = 30                   # 進正式統計至少幾次交易
MIN_TRADES_EACH_PERIOD = 10       # 前段、近一年各至少幾次
BIG_EVENT_AMOUNT = 5_000_000      # 次數不足但單筆中位數 ≥ 500 萬，另列「大額少量」
OVERNIGHT_SOLD_SHARE = 0.5        # 隔一個交易日就賣掉一半以上＝隔日沖交易
OVERNIGHT_BRANCH_RATE = 0.5       # 隔日沖交易占一半以上＝隔日沖分點
HQ_OWN_SHARE = 0.10               # 發行商總公司：自家權證占成交一成以上＝造市
MM_TOP_ISSUER_SHARE = 0.5         # 任何分點：單一發行商占一半以上，且
MM_WARRANTS_PER_DAY = 100         # 平均每天交易超過 100 檔權證＝造市
RECENT_MONTHS = 12
MAX_LUCK_RATE = 0.05              # 多重比較後，入榜名單中預期靠運氣的比例上限
MAX_MISSING_DAY_PCT = 1.0
MAX_UNMATCHED_AMOUNT_PCT = float(os.getenv("MAX_IDENTITY_UNMATCHED_PCT", "5"))

DOWNLOAD_WORKERS = max(int(os.getenv("DOWNLOAD_WORKERS", "3")), 1)
DOWNLOAD_CUTOFF_MINUTES = float(os.getenv("DOWNLOAD_CUTOFF_MINUTES", "0"))   # 0＝不限時
FORCE_REDOWNLOAD_DATES = os.getenv("FORCE_REDOWNLOAD_DATES", "").strip()
EXCEL_PASSWORD = os.getenv("WINRATE_EXCEL_PASSWORD", "")
REQUIRE_EXCEL_PASSWORD = os.getenv("REQUIRE_EXCEL_PASSWORD", "0").strip() in ("1", "true", "yes")
EXIT_CONTINUE = 75                # 還沒下載完，請用同一份快取再跑一次

DAILY_DIR = base.CACHE_ROOT / "daily"
UNDERLYING_DIR = base.CACHE_ROOT / "underlying_close"
STATE_PATH = base.CACHE_ROOT / "all_broker_state.json"
DAILY_COLUMNS = ["broker", "code", "buy_qty", "sell_qty", "buy_amt", "sell_amt"]

# 權證名稱裡的發行商簡稱 → 該發行商總公司在分點資料裡的名稱
ISSUER_HEAD_OFFICES = {
    "元大": ("元大",), "凱基": ("凱基",), "群益": ("群益", "群益金鼎"), "國票": ("國票",),
    "統一": ("統一",), "永豐": ("永豐", "永豐金"), "元富": ("元富",), "富邦": ("富邦",),
    "國泰": ("國泰",), "中信": ("中信", "中國信託"), "兆豐": ("兆豐",), "台新": ("台新",),
    "第一": ("第一金",), "麥證": ("麥格理", "港商麥格理"), "康和": ("康和",), "新光": ("新光",),
    "玉山": ("玉山",), "華南": ("華南永昌",), "法興": ("法興", "法國興業"),
}


# ---------------------------------------------------------------- 逐日下載
def broker_code(value: Any) -> str:
    """分點代號有分大小寫：9A9g 是永豐金內湖、9A9G 是永豐金天母，絕對不能轉大小寫。"""
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in ("nan", "none") else text


def compact_day(raw: pd.DataFrame, day: str) -> tuple[pd.DataFrame, dict[str, str], int]:
    """全市場日檔 → 每個「分點＋權證」一列。回傳（資料, 分點名稱, 無效列數）。"""
    price = pd.to_numeric(raw["price"], errors="coerce").to_numpy(dtype=float)
    buy = pd.to_numeric(raw["buy"], errors="coerce").to_numpy(dtype=float)
    sell = pd.to_numeric(raw["sell"], errors="coerce").to_numpy(dtype=float)
    codes, code_values = pd.factorize(raw["stock_id"], use_na_sentinel=True)
    brokers, broker_values = pd.factorize(raw["securities_trader_id"], use_na_sentinel=True)
    code_names = np.array([base.normalize_code(v) for v in code_values], dtype=object)
    broker_names = np.array([broker_code(v) for v in broker_values], dtype=object)
    with np.errstate(invalid="ignore"):
        valid = (np.isfinite(price) & (price > 0) & (buy >= 0) & (sell >= 0)
                 & (np.mod(buy, 1) == 0) & (np.mod(sell, 1) == 0) & (codes >= 0) & (brokers >= 0))
    if len(code_names):
        valid &= np.array([bool(v) for v in code_names])[np.maximum(codes, 0)]
    if len(broker_names):
        valid &= np.array([bool(v) for v in broker_names])[np.maximum(brokers, 0)]
    invalid_rows = int((~valid).sum())
    work = pd.DataFrame({
        "broker": broker_names[brokers[valid]], "code": code_names[codes[valid]],
        "buy_qty": buy[valid], "sell_qty": sell[valid],
        "buy_amt": price[valid] * buy[valid], "sell_amt": price[valid] * sell[valid],
    })
    work = work[(work["buy_qty"] > 0) | (work["sell_qty"] > 0)]
    if work.empty:
        raise RuntimeError(f"{day} 沒有任何有效買賣")
    grouped = work.groupby(["broker", "code"], as_index=False, sort=True)[DAILY_COLUMNS[2:]].sum()
    for column in DAILY_COLUMNS[2:]:
        grouped[column] = grouped[column].round().astype("int64")
    labels = raw.loc[valid, ["securities_trader_id", "securities_trader"]].drop_duplicates("securities_trader_id")
    names = {broker_code(c): str(n or "").strip() for c, n in labels.itertuples(index=False, name=None)}
    return grouped, names, invalid_rows


def daily_path(day: str) -> Path:
    return DAILY_DIR / f"{day}.parquet"


def save_daily(frame: pd.DataFrame, day: str) -> None:
    path = daily_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        frame.to_parquet(temp, index=False, compression="zstd")
        check = pd.read_parquet(temp)
        if list(check.columns) != DAILY_COLUMNS or len(check) != len(frame):
            raise RuntimeError(f"{day} 存檔後檢查不一致")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def load_state() -> dict[str, Any]:
    state = {"empty": [], "failed": {}, "names": {}, "invalid_rows": {}}
    if STATE_PATH.exists():
        try:
            state.update(json.loads(STATE_PATH.read_text(encoding="utf-8")))
        except Exception as exc:
            print(f"⚠️ 狀態檔無法讀取，改由已存檔日期重建：{type(exc).__name__}: {exc}", flush=True)
    return state


def successful_days() -> list[str]:
    return sorted(p.stem for p in DAILY_DIR.glob("*.parquet") if p.stat().st_size > 0)


def remember_names(state: dict[str, Any], names: dict[str, str], day: str) -> None:
    """同一代號改名時，用最近一天的名稱。"""
    for code, name in names.items():
        known = state["names"].get(code)
        if name and (known is None or day >= known[1]):
            state["names"][code] = [name, day]


def download_missing_days(state: dict[str, Any], expected: list[str], deadline: float) -> bool:
    """下載還沒有的交易日；時間到就停，回傳是否已全部處理完。"""
    done = set(successful_days())
    forced = {base.iso_date(x) for x in re.split(r"[,，\s]+", FORCE_REDOWNLOAD_DATES) if base.iso_date(x)}
    recent = set(expected[-5:])          # 最近幾天可能只是還沒發布，每次都重問
    skip = set(state["empty"]) - recent - forced
    queue = deque(d for d in expected if d in forced or (d not in done and d not in skip))
    print(f"【下載】預期 {len(expected):,} 個交易日｜已有 {len(done):,}｜待下載 {len(queue):,}", flush=True)
    processed = errors_in_row = 0
    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        running: deque = deque()
        while queue or running:
            expired = bool(deadline) and time.monotonic() >= deadline
            while queue and not expired and len(running) < DOWNLOAD_WORKERS:
                day = queue.popleft()
                running.append((day, pool.submit(base.download_warrant_day, day)))
            if not running:
                break
            day, future = running.popleft()
            state["failed"].pop(day, None)
            state["empty"] = [d for d in state["empty"] if d != day]
            try:
                result = future.result()
                if result.status == "ok":
                    frame, names, invalid = compact_day(result.frame, day)
                    save_daily(frame, day)
                    remember_names(state, names, day)
                    state["invalid_rows"][day] = invalid
                elif result.status == "empty":
                    state["empty"].append(day)
                else:
                    raise RuntimeError(result.reason)
                errors_in_row = 0
            except Exception as exc:
                errors_in_row += 1
                state["failed"][day] = f"{type(exc).__name__}: {exc}"[:300]
                print(f"  ❌ {day}：{state['failed'][day]}", flush=True)
            base.atomic_write_json(state, STATE_PATH)
            processed += 1
            if processed % 20 == 0:
                print(f"  進度 {processed:,}｜剩 {len(queue) + len(running):,}", flush=True)
            if errors_in_row >= 5:
                queue.clear()
                for _, waiting in running:
                    waiting.cancel()
                raise RuntimeError(f"連續 {errors_in_row} 天下載失敗，先停止：{state['failed'][day]}")
    print(f"  本次處理 {processed:,} 天｜剩 {len(queue):,} 天", flush=True)
    return not queue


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


def collect_events(days: list[str], contracts: pd.DataFrame, names: dict[str, str]) -> dict[str, Any]:
    """第一次掃描：找出所有事件，並累計各分點的成交結構與每日均價。"""
    reader = DayReader(contracts)
    is_call = contracts["is_call"].to_numpy(dtype=bool)
    targets, target_values = pd.factorize(contracts["target"])
    issuers, issuer_values = pd.factorize(contracts["issuer"])
    issuer_id = {name: i for i, name in enumerate(issuer_values) if name}      # 看不出發行商的不可當成自家權證
    listed_before = (contracts["list_date"] < days[0]).to_numpy(dtype=bool)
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

        # 全市場當日均價，用來替還沒賣完的部位估價
        by_contract = frame.groupby("contract", sort=True)[["buy_qty", "buy_amt"]].sum()
        by_contract = by_contract[by_contract["buy_qty"] > 0]
        prices.append(np.column_stack([
            by_contract.index.to_numpy(dtype=float), np.full(len(by_contract), index, dtype=float),
            by_contract["buy_amt"].to_numpy(dtype=float) / by_contract["buy_qty"].to_numpy(dtype=float)]))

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
        old = listed_before[part["contract"].to_numpy()]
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


def classify_market_makers(collected: dict[str, Any], codes: dict[int, str],
                           names: dict[str, str]) -> dict[int, str]:
    issuer_values = list(collected["issuers"])
    reasons = {}
    for number, table in enumerate(collected["issuer_turnover"]):
        total = table.sum()
        if total <= 0:
            continue
        own = head_office_issuer(names.get(codes[number], ""))
        if own and own in issuer_values:
            share = table[issuer_values.index(own)] / total
            if share >= HQ_OWN_SHARE:
                reasons[number] = f"發行商總公司，自家權證占成交 {share:.0%}"
                continue
        known = np.array([bool(name) for name in issuer_values])
        top = float(np.where(known, table, 0).max() / total)
        per_day = collected["warrants_per_day"][number]
        if top >= MM_TOP_ISSUER_SHARE and per_day >= MM_WARRANTS_PER_DAY:
            reasons[number] = f"造市：單一發行商占成交 {top:.0%}，平均每天 {per_day:.0f} 檔"
    return reasons


def summarize_brokers(events: pd.DataFrame, trades: pd.DataFrame, days: list[str], codes: dict[int, str],
                      names: dict[str, str], market_makers: dict[int, str],
                      target_labels: Callable[[int], str]) -> tuple[pd.DataFrame, dict[str, Any]]:
    checked = events[events["has_next_day"]]
    overnight_rate = checked.groupby("broker")["overnight"].mean()
    median_amount = events.groupby("broker")["amount"].median()
    mean_amount = events.groupby("broker")["amount"].mean()
    overnight_branches = set(overnight_rate[overnight_rate >= OVERNIGHT_BRANCH_RATE].index)

    settled = trades[trades["matured"] & ~trades["unknown"]].copy()
    in_pool = ~settled["broker"].isin(set(market_makers) | overnight_branches)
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
    recent_start = (pd.Timestamp(last_matured) - pd.DateOffset(months=RECENT_MONTHS)).strftime("%Y-%m-%d")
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
    qualified = table.index[table["status"] == "合格"]
    table["luck_adjusted"] = np.nan
    if len(qualified):
        table.loc[qualified, "luck_adjusted"] = adjust_for_many(table.loc[qualified, "luck"].to_numpy(dtype=float))
    for i in qualified:
        row, missing = table.loc[i], []
        for label, text in (("early", "前段"), ("recent", "近一年")):
            if row[f"{label}_trades"] < MIN_TRADES_EACH_PERIOD:
                missing.append(f"{text}不到 {MIN_TRADES_EACH_PERIOD} 次")
            else:
                if row[f"{label}_excess"] <= 0:
                    missing.append(f"{text}勝率沒贏過同期全體")
                if row[f"{label}_ret"] <= 0:
                    missing.append(f"{text}整體虧錢")
        if row["luck_adjusted"] > MAX_LUCK_RATE:
            missing.append("無法排除運氣")
        table.at[i, "reason"] = "；".join(missing)
        if not missing:
            table.at[i, "status"] = "入榜"
    info = {"recent_start": recent_start, "last_matured": last_matured, "pool_trades": overall_size,
            "pool_rate": overall_wins / overall_size if overall_size else 0.0,
            "unknown_trades": int(unsettled.sum()), "settled_trades": len(settled)}
    return table, info


# ---------------------------------------------------------------- Excel
PERCENT, NUMBER, ONE = "0.0%", "#,##0", "0.0"
MAIN_COLUMNS: list[tuple[str, str, Optional[str], int]] = [
    ("分點", "name", None, 18), ("代號", "code", None, 8), ("勝率", "win_rate", PERCENT, 8),
    ("交易次數", "trades", NUMBER, 9), ("同期全體勝率", "expected", PERCENT, 13), ("高出全體", "excess", PERCENT, 10),
    ("保守勝率", "wilson", PERCENT, 10), ("平均報酬", "ret_mean", PERCENT, 10), ("報酬中位數", "ret_median", PERCENT, 11),
    ("整體報酬", "ret_weighted", PERCENT, 10), ("平均賺", "gain_mean", PERCENT, 9), ("平均賠", "loss_mean", PERCENT, 9),
    ("賺賠比", "payoff", "0.00", 8), ("平均持有天數", "days_mean", ONE, 13), ("持有天數中位", "days_median", ONE, 13),
    ("滿兩個月沒賣完", "left_rate", PERCENT, 15), ("隔日沖比例", "overnight", PERCENT, 11),
    ("平均單筆(萬)", "amount_mean", "wan", 13), ("單筆中位(萬)", "amount_median", "wan", 13),
    ("前段勝率", "early_rate", PERCENT, 10), ("前段次數", "early_trades", NUMBER, 9),
    ("近一年勝率", "recent_rate", PERCENT, 11), ("近一年次數", "recent_trades", NUMBER, 11),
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


def write_excel(path: Path, table: pd.DataFrame, trades: pd.DataFrame, days: list[str], info: dict[str, Any],
                checks: list[tuple[str, str]], target_labels: Callable[[int], str], sample: bool = False) -> None:
    def pick(status: Iterable[str], order: list[str]) -> list[dict[str, Any]]:
        part = table[table["status"].isin(list(status))]
        return part.sort_values(order, ascending=False).to_dict("records")

    listed = pick(["入榜"], ["wilson", "ret_weighted"])
    for number, row in enumerate(listed, start=1):
        row["rank"] = number
    qualified = pick(["入榜", "合格"], ["wilson", "ret_weighted"])
    for row in qualified:
        row["result"] = "入榜" if row["status"] == "入榜" else row["reason"]
    large = pick(["大額少量"], ["amount_median"])
    for row in large:
        row["record"] = f"{row['wins']} 勝／{row['trades']} 次"
        row["note"] = "次數太少，只看買法" if row["trades"] < 10 else "次數偏少，僅供參考"
    filtered = sorted(pick(["隔日沖", "造市", "次數不足"], ["trades"]), key=lambda r: r["status"])
    count = table["status"].value_counts()

    book = Workbook()
    book.remove(book.active)
    guide = book.create_sheet("說明")
    lines = [("全分點權證勝率統計" + ("（假資料範例，不是真實成績）" if sample else ""), ""), ("", "")]
    lines += [
        ("資料期間", f"{days[0]} ～ {days[-1]}，共 {len(days):,} 個交易日"),
        ("統計到哪天買進", f"{info['last_matured']}（之後買的還沒滿兩個月，不算）"),
        ("前段／近一年分界", info["recent_start"]),
        ("全體分點勝率", f"{info['pool_rate']:.1%}（{info['pool_trades']:,} 次交易，不含造市與隔日沖分點）"),
        ("結果", f"入榜 {count.get('入榜', 0)}｜合格但未入榜 {count.get('合格', 0)}｜大額少量 {count.get('大額少量', 0)}"
                 f"｜已過濾：隔日沖 {count.get('隔日沖', 0)}、次數不足 {count.get('次數不足', 0)}、造市 {count.get('造市', 0)}"),
        ("", ""), ("統一規則", "所有分點完全相同，沒有例外"),
        ("什麼算一筆", f"同分點、同一檔股票、同一天，認購權證淨買 {EVENT_MIN_AMOUNT / 1e4:,.0f} 萬以上"),
        ("連續加碼", f"{MERGE_GAP_DAYS} 個交易日內又買同一檔股票，合併算一次交易"),
        ("怎麼算輸贏", f"每筆買進都只看 {HORIZON_MONTHS} 個月：賣掉的用實際賣價，沒賣完的用滿 {HORIZON_MONTHS} 個月當時市價，先到期的用到期價"),
        ("賣出怎麼對應", "同一檔權證先買的先賣，小額買進也排進順序"),
        ("交易成本", f"手續費買賣各 {FEE_RATE:.4%}、賣出稅 {TAX_RATE:.1%}，扣完大於 0 才算贏"),
        ("不算的權證", f"{days[0]} 以前上市的權證，因為看不到完整買賣"),
        ("", ""), ("過濾條件", ""),
        ("隔日沖", f"隔一個交易日就賣掉一半以上的買進，占全部買進 {OVERNIGHT_BRANCH_RATE:.0%} 以上 → 整個分點過濾"),
        ("次數不足", f"少於 {MIN_TRADES} 次交易"),
        ("大額少量", f"少於 {MIN_TRADES} 次，但單筆中位數 {BIG_EVENT_AMOUNT / 1e4:,.0f} 萬以上 → 保留在獨立分頁"),
        ("造市", f"發行商總公司自家權證占成交 {HQ_OWN_SHARE:.0%} 以上；或任何分點單一發行商占 {MM_TOP_ISSUER_SHARE:.0%} 以上且每天交易 {MM_WARRANTS_PER_DAY} 檔以上"),
        ("", ""), ("入榜條件", "全部都要符合"),
        ("1", f"前段和近一年各至少 {MIN_TRADES_EACH_PERIOD} 次"),
        ("2", "兩段期間的勝率都高於同月份的其他分點"),
        ("3", "兩段期間整體都賺錢"),
        ("4", f"排除運氣：同時比較所有分點後，名單裡預期靠運氣的比例不超過 {MAX_LUCK_RATE:.0%}"),
        ("", ""), ("欄位說明", ""),
        ("保守勝率", "考慮次數多寡後的勝率下限，次數越少扣越多；排名用這個"),
        ("賺賠比", "平均賺的幅度 ÷ 平均賠的幅度"),
        ("整體報酬", "全部投入金額加總後的報酬，買越多影響越大"),
        ("平均持有天數", f"日曆天；最多算到 {HORIZON_MONTHS} 個月"),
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

    show = table[table["status"].isin(["入榜", "大額少量"])].set_index("broker")["name"].to_dict()
    detail = trades[trades["broker"].isin(show) & trades["matured"]].sort_values(["broker", "start"])
    detail_rows = [{
        "name": show[t.broker], "target": target_labels(t.target), "start": days[t.start], "last": days[t.last],
        "buys": t.buys, "cost": t.cost, "ret": None if t.unknown else t.ret,
        "result": "無法估價，未計入" if t.unknown else ("勝" if t.win else "敗"), "days": t.days, "left": t.left_share,
    } for t in detail.itertuples(index=False)]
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
            collected: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    collected = collected or collect_events(days, contracts, names)
    lots, oversold_pct = match_sales(days, collected)
    lots = value_leftovers(lots, days, contracts, collected["prices"], close_loader)
    events, trades = build_trades(lots, days)
    codes = {number: code for code, number in collected["reader"].brokers.items()}
    market_makers = classify_market_makers(collected, codes, names)
    title = contracts.drop_duplicates("target").set_index("target")["target_name"].to_dict()
    target_values = collected["targets"]

    def target_labels(number: int) -> str:
        code = str(target_values[int(number)])
        return f"{code} {title.get(code) or ''}".strip()

    table, info = summarize_brokers(events, trades, days, codes, names, market_makers, target_labels)
    info.update(oversold_pct=oversold_pct, lots=lots, methods=lots["method"].value_counts().to_dict())
    return {"table": table, "trades": trades, "events": events, "info": info, "collected": collected,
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
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    expected = [d for d in base.trading_dates() if d >= START_DAY]
    if not download_missing_days(state, expected, deadline):
        print("⏸️ 時間到，已下載的都存好了；再跑一次會從這裡接著下載。", flush=True)
        return EXIT_CONTINUE

    days = [d for d in successful_days() if d >= START_DAY]
    if not days:
        raise RuntimeError("沒有任何成功下載的日期")
    missing = [d for d in expected if d <= days[-1] and d not in set(days)]
    if len(missing) / len(expected) * 100 > MAX_MISSING_DAY_PCT:
        raise RuntimeError(f"缺少 {len(missing)} 個交易日，超過 {MAX_MISSING_DAY_PCT:g}%，不產出統計："
                           + "、".join(missing[:20]))
    names = {code: value[0] for code, value in state["names"].items()}

    print("【權證主檔】", flush=True)
    contracts = build_contracts(base.build_warrant_identity_index(), base.build_warrant_contract_index())
    print("【統計】", flush=True)
    collected = collect_events(days, contracts, names)
    unmatched = collected["unmatched_amount"] / collected["total_amount"] * 100
    if unmatched > MAX_UNMATCHED_AMOUNT_PCT:
        raise RuntimeError(f"有 {unmatched:.2f}% 的成交金額對不到標的，超過 {MAX_UNMATCHED_AMOUNT_PCT:g}%，不產出統計")
    result = analyse(days, contracts, names, load_underlying_close, collected)
    info = result["info"]
    checks = [
        ("缺少的交易日", "無" if not missing else f"{len(missing)} 天：" + "、".join(missing)),
        ("對不到標的的成交金額", f"{unmatched:.2f}%（大額買進 {len(collected['unmatched_pairs']):,} 組未計入）"),
        ("無效資料列", f"{sum(state['invalid_rows'].values()):,} 列已略過"),
        ("賣出多於已知買進", f"{info['oversold_pct']:.2f}%（越接近 0 代表買賣紀錄越完整）"),
        ("太早上市而未計入", f"{collected['too_old_events']:,} 筆買進"),
        ("無法估價而未計入", f"{info['unknown_trades']:,} 次交易（已計入 {info['settled_trades']:,} 次）"),
        ("結算方式（買進明細筆數）", "、".join(f"{k} {v:,}" for k, v in info["methods"].items())),
        ("程式版本", PROGRAM_VERSION),
    ]
    path = base.OUTPUT_DIR / f"all_broker_winrate_{days[-1].replace('-', '')}.xlsx"
    write_excel(path, result["table"], result["trades"], days, info, checks, result["target_labels"])
    if EXCEL_PASSWORD:
        protect_excel(path, EXCEL_PASSWORD)
    counts = result["table"]["status"].value_counts().to_dict()
    print(f"✅ 完成｜{days[0]}～{days[-1]}｜" + "｜".join(f"{k} {v}" for k, v in counts.items())
          + f"｜{(time.monotonic() - started) / 60:.1f} 分鐘", flush=True)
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
                raw = pd.DataFrame(rows, columns=["securities_trader_id", "stock_id", "price", "buy", "sell"])
                raw["securities_trader"], raw["date"] = raw["securities_trader_id"], day
                frame, _, invalid = compact_day(raw, day)
                assert invalid == 0
                save_daily(frame, day)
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


if __name__ == "__main__":
    raise SystemExit(main())
