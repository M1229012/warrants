"""Request-scoped deadline and provider budget; safe to share across worker threads."""
from contextvars import ContextVar
from contextlib import contextmanager
import asyncio
import threading
import time
import pandas as pd

STATE = ContextVar('ace_request_state', default=None)
CLOCK = threading.local()
_LOCK = threading.RLock()

def state():
    return getattr(CLOCK, 'state', None) or STATE.get()

_ASKED = [time.monotonic()]   # 最近一次有人發問的時間（開機先算一次）

def idle_seconds():
    """已經多久沒有人發問（秒）。"""
    return time.monotonic() - _ASKED[0]

def new_state(seconds):
    _ASKED[0] = time.monotonic()
    return {'deadline': time.monotonic() + seconds, 'calls': 0, 'cancelled': False}

def check_budget(reserve=0):
    s = state()
    if s and (s.get('cancelled') or time.monotonic() + reserve >= s['deadline']):
        raise TimeoutError('整題處理逾時；未完成的分析不能當作無型態')

def reserve_call(max_calls):
    with _LOCK:
        check_budget()
        s = state()
        if s:
            if s['calls'] >= max_calls:
                raise TimeoutError('整題 Gemini 呼叫次數已達上限')
            s['calls'] += 1

@contextmanager
def scope(s):
    token = STATE.set(s)
    try:
        yield
    finally:
        STATE.reset(token)

FINISH_SECONDS = 60.0   # 第一張圖送到之後，第二張圖、統計等收尾最多再給這麼多秒

@contextmanager
def paused(max_seconds):
    """這段時間不算進整題期限（最多 max_seconds 秒）：先把期限往後推，做完把沒用到的還回去。
    給「不是這題在拖」的等待用：等自己的上一題、第一次補一年分點。"""
    s = state()
    with _LOCK:
        active = bool(s) and not s.get('cancelled') and time.monotonic() < s['deadline']
        if active:
            s['deadline'] += max_seconds
    began = time.monotonic()
    try:
        yield
    finally:
        if active:
            with _LOCK:
                s['deadline'] -= max(0.0, max_seconds - (time.monotonic() - began))

def on_delivered(fn):
    """等圖真的送到會員手上才做（扣次數用）；逾時就不會做。
    state 沒有 on_delivered＝不是 Discord 問答（指令列、測試），馬上做。"""
    waiting = (state() or {}).get('on_delivered')
    if waiting is None:
        fn()
    else:
        waiting.append(fn)

def delivered():
    """第一張圖已送到：之後逾時也不可以刪掉它，收尾另外給 FINISH_SECONDS 秒。回傳等到現在才要做的事。"""
    s = state() or {}
    s['delivered'] = True
    s['finish_by'] = time.monotonic() + FINISH_SECONDS
    return s.pop('on_delivered', None) or []

async def run_until_deadline(coro, s):
    """跑到這題的期限為止，到期就取消並丟 TimeoutError。期限中途會變（paused、delivered），所以最多每秒重看一次。"""
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            left = max(s['deadline'], s.get('finish_by', 0.0)) - time.monotonic()
            if left <= 0:
                s['cancelled'] = True
                break
            await asyncio.wait({task}, timeout=min(1.0, left))
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
    if s.get('cancelled') and task.cancelled():
        raise asyncio.TimeoutError()
    return task.result()

def consecutive_sessions(a, b, sessions=None):
    a, b = pd.Timestamp(a).normalize(), pd.Timestamp(b).normalize()
    if b <= a:
        return False
    if sessions is not None:
        ds = sorted(set(pd.Timestamp(d).normalize() for d in sessions))
        return a in ds and b in ds and ds.index(b) == ds.index(a) + 1
    # Without a verified market calendar, never bridge a missing weekday.
    return b == a + pd.offsets.BDay(1)
