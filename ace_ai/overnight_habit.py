"""隔日沖（測試版 10-15）：分點慣性看全市場，買超當天就判斷，隔天資料進來再驗證。

只讀本機現股分點資料庫（spot_branch_daily／spot_branch_days／spot_history_bars），不連網；慣性表快取 6 小時。
大量買超＝當天淨買占該股當日成交量 ≥ BIG_SHARE（5%），重押 ≥ HEAVY_SHARE（10%），且 ≥ MIN_LOTS 張（排除極冷門股）；
門檻依 10-15 實測：上榜買超分點中位數 0.75%、P90 4.4%；當日第 1 大買超中位數 6.4%、P75 11.5%。
沒有當日成交量的股票日不列入統計（不拿張數代替）。
隔日反向＝下一個完整交易日同分點淨賣 ≥ 前一天淨買 × REVERSE（隔天沒上榜＝沒有大量賣出）。
慣性分點＝全市場核對 ≥ MIN_CHECKED 次、跨 ≥ MIN_STOCKS 檔、反向比例 ≥ MIN_RATE。
"""
from __future__ import annotations

import os
import threading
import time
from statistics import median

import local_market_cache as store

BIG_SHARE = float(os.getenv("TEST_OVERNIGHT_BIG_SHARE", ".05"))
HEAVY_SHARE = float(os.getenv("TEST_OVERNIGHT_HEAVY_SHARE", ".10"))
MIN_LOTS = float(os.getenv("TEST_OVERNIGHT_MIN_LOTS", "20"))
REVERSE = float(os.getenv("TEST_OVERNIGHT_REVERSE", ".5"))
MIN_CHECKED, MIN_STOCKS, MIN_RATE = 10, 3, 60.0
TTL = 6 * 3600
_LOCK = threading.Lock()
_CACHE = {"at": 0.0, "table": None, "stocks": 0}


def _volumes(conn, code):
    """{(股票, 日期): 成交張數}；spot_history_bars 的 volume 是股數。"""
    try:
        rows = conn.execute("SELECT stock_code, date, volume FROM spot_history_bars WHERE confirmed=1 AND volume>0 "
                            "AND stock_code=?", (code,)).fetchall()
    except Exception:          # 舊資料庫還沒有價格表
        return {}
    return {(c, d): float(v) / 1000 for c, d, v in rows}


def _stocks():
    """一檔一檔給 (股票, 完整交易日, 分點列, 成交量)：上百萬列一次全讀進來，記憶體會多用好幾百 MB。"""
    with store._db() as conn:
        codes = conn.execute("SELECT DISTINCT stock_code FROM spot_branch_days WHERE status='complete' ORDER BY stock_code").fetchall()
        for (code,) in codes:
            days = conn.execute("SELECT date FROM spot_branch_days WHERE stock_code=? AND status='complete' ORDER BY date", (code,)).fetchall()
            rows = conn.execute("SELECT date, branch_name, net FROM spot_branch_daily WHERE stock_code=?", (code,)).fetchall()
            yield code, [d for (d,) in days], rows, _volumes(conn, code)


def _priced_stocks():
    """有成交量資料的股票檔數。"""
    try:
        with store._db() as conn:
            return conn.execute("SELECT COUNT(DISTINCT stock_code) FROM spot_history_bars WHERE confirmed=1 AND volume>0").fetchone()[0]
    except Exception:          # 舊資料庫還沒有價格表
        return 0


def _count():
    """把全部股票讀一遍，算出 (慣性表, 有成交量資料的股票檔數)。"""
    stats = {}
    for code, days, rows, volume in _stocks():
        next_day, by_day = dict(zip(days, days[1:])), {}
        for date, branch, net in rows:
            by_day.setdefault(date, {})[branch] = float(net or 0)
        for date, branches in by_day.items():
            nxt, vol = next_day.get(date), volume.get((code, date))
            if nxt is None or nxt not in by_day or not vol:
                continue
            for branch, net in branches.items():
                if net < MIN_LOTS or net / vol < BIG_SHARE:
                    continue
                s = stats.setdefault(branch, {"checked": 0, "reverse": 0, "heavy_checked": 0, "heavy_reverse": 0,
                                              "stocks": set(), "pcts": []})
                heavy = net / vol >= HEAVY_SHARE
                reversed_ = -by_day[nxt].get(branch, 0.0) >= net * REVERSE
                s["checked"] += 1
                s["heavy_checked"] += heavy
                s["stocks"].add(code)
                if reversed_:
                    s["reverse"] += 1
                    s["heavy_reverse"] += heavy
                    s["pcts"].append(round(-by_day[nxt][branch] / net * 100))
    table = {}
    for branch, s in stats.items():
        rate = s["reverse"] / s["checked"] * 100
        if s["checked"] >= MIN_CHECKED and len(s["stocks"]) >= MIN_STOCKS and rate >= MIN_RATE:
            table[branch] = {"checked": s["checked"], "reverse": s["reverse"], "rate": round(rate, 1),
                             "heavy_checked": s["heavy_checked"], "heavy_reverse": s["heavy_reverse"],
                             "stocks": len(s["stocks"]), "median_reverse_pct": median(s["pcts"]) if s["pcts"] else None}
    return table, _priced_stocks()


def habits(force=False):
    """{分點: {checked, reverse, rate, heavy_checked, heavy_reverse, stocks, median_reverse_pct}}；只回傳達到慣性門檻的分點。"""
    with _LOCK:
        if force or _CACHE["table"] is None or time.time() - _CACHE["at"] >= TTL:
            table, stocks = _count()
            _CACHE.update(at=time.time(), table=table, stocks=stocks)
        return _CACHE["table"], _CACHE["stocks"]


def refresh():
    """背景用：還沒算過、或再 30 分鐘就過期，先算好換上，會員發問時不用等它把全部股票讀一遍。
    計算時不佔鎖，這段期間的問題照常用原本那份（還沒過期）。有重算回 True。"""
    if _CACHE["table"] is not None and time.time() - _CACHE["at"] < TTL - 1800:
        return False
    table, stocks = _count()
    with _LOCK:
        _CACHE.update(at=time.time(), table=table, stocks=stocks)
    return True


def _limit_up(stock_code, date):
    """當天是否收漲停（漲幅 ≥ 9.5%，台股漲停 10% 含跳動單位捨入）。沒有日 K 回傳 None。"""
    if not date:
        return None
    try:
        with store._connect() as conn:
            rows = conn.execute("SELECT date, close FROM spot_history_bars WHERE stock_code=? AND confirmed=1 AND date<=? "
                                "ORDER BY date DESC LIMIT 2", (stock_code, date)).fetchall()
    except Exception:
        return None
    if len(rows) < 2 or rows[0][0] != date or not rows[1][1]:   # 當天日 K 還沒存：不拿前一天代替
        return None
    return rows[0][1] / rows[1][1] - 1 >= .095


def _tier(share):
    return "重押" if share is not None and share >= HEAVY_SHARE * 100 else "大量" if share is not None and share >= BIG_SHARE * 100 else ""


def check(stock_code, report):
    """最新完整日的主要買盤中，慣性分點佔多少（當天判斷）＋前一日慣性買盤今天有沒有賣（驗證）。"""
    table, universe = habits()
    latest = report.get("latest_complete_date")
    with store._connect() as conn:
        volume = _volumes(conn, stock_code)
        if not latest:   # 分點動向流程沒有帶報表：直接讀本機最新完整日
            row = conn.execute("SELECT MAX(date) FROM spot_branch_days WHERE stock_code=? AND status='complete'", (stock_code,)).fetchone()
            latest = row[0] if row else None
            report = {"latest_complete_date": latest, "latest_top_buy": [
                {"branch": b, "net": n} for b, n in conn.execute(
                    "SELECT branch_name, net FROM spot_branch_daily WHERE stock_code=? AND date=? AND net>0 ORDER BY net DESC LIMIT 5",
                    (stock_code, latest)).fetchall()]} if latest else {}
    vol = volume.get((stock_code, latest))
    limit_up = _limit_up(stock_code, latest)
    top = [x for x in report.get("latest_top_buy") or [] if float(x.get("net") or 0) > 0]
    total = sum(float(x["net"]) for x in top)
    buyers = []
    for x in top:
        share = round(float(x["net"]) / vol * 100, 2) if vol else None
        # 收漲停＋大量買超＝疑似鎖漲停買盤：成本約在漲停價，隔日沖最典型的買法
        buyers.append(dict(branch=x["branch"], net_lots=x["net"], volume_pct=share, tier=_tier(share),
                           limit_lock=bool(limit_up and _tier(share)), habit=table.get(x["branch"])))
    flagged = [b for b in buyers if b["habit"]]
    out = {"data_date": latest, "day_volume_lots": vol, "limit_up": limit_up,
           "universe_stocks": universe, "habit_branches_known": len(table),
           "top_buyers": buyers,
           "habit_share_of_top_buy_pct": round(sum(float(b["net_lots"]) for b in flagged) / total * 100, 1) if total else None,
           "habit_share_of_volume_pct": round(sum(float(b["net_lots"]) for b in flagged) / vol * 100, 1) if vol and flagged else None}
    try:
        with store._connect() as conn:
            dates = [d for (d,) in conn.execute(
                "SELECT date FROM spot_branch_days WHERE stock_code=? AND status='complete' AND date<=? ORDER BY date DESC LIMIT 2",
                (stock_code, latest)).fetchall()]
            if len(dates) == 2:
                prev = dict(conn.execute("SELECT branch_name, net FROM spot_branch_daily WHERE stock_code=? AND date=?",
                                         (stock_code, dates[1])).fetchall())
                today = dict(conn.execute("SELECT branch_name, net FROM spot_branch_daily WHERE stock_code=? AND date=?",
                                          (stock_code, dates[0])).fetchall())
                pv = volume.get((stock_code, dates[1]))
                prev_lock = bool(_limit_up(stock_code, dates[1]))   # 前一天鎖漲停的大量買盤，不是慣性分點也一起驗證
                out["verify_previous_day"] = [
                    {"branch": b, "buy_date": dates[1], "buy_lots": n, "volume_pct": round(float(n) / pv * 100, 2),
                     "next_day_net_lots": today.get(b, 0), "reversed": -float(today.get(b, 0)) >= float(n) * REVERSE}
                    for b, n in prev.items() if (b in table or prev_lock) and pv and float(n) >= MIN_LOTS and float(n) / pv >= BIG_SHARE]
    except Exception:
        pass
    return out
