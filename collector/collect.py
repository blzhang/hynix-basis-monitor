"""采集器：10 秒对齐快照 + 7709 盘口变动旁录。

采样周期定 10 秒的依据不是限频，是信息增益与对数据源的礼貌边界：
  - Naver 自家前端 pollingInterval=7000，取 10s 比它慢，不至于被封。
    数据源被封是本项目最大的单点风险，宁可慢
  - 7709 tick 5.2bps、正股 tick 5.9bps，而 basis 的 σ 预期在几十 bps 量级
  - 有信息量的事件（韩国开盘跳空、14:30 交接、HK 开盘补涨）都是分钟级

韩国休市时把 Naver 降到 60s：价格已冻结，采更密没有信息增益，
但仍要采，因为盘后（시간외）会有成交。

设计要点
  - 只写库，不做换算（口径参数会反复调，不能污染原始数据）
  - 任一数据源失败绝不中断整轮：记 error 入库，缺格好过停机
  - slot_ts（对齐格）与 ts（实际采集时刻）分开存，才能事后审计对齐误差
"""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import sources as S       # noqa: E402
from collector import store              # noqa: E402

SLOT_SEC = 10
ROUND_BUDGET = 8            # 单轮 HTTP 超时预算（秒），必须 < SLOT_SEC
MARKET_STATE_EVERY = 4      # 40 秒

# (fetcher, 韩国开市时的 every, 韩国休市时的 every)
TIERS: list[tuple] = [
    (S.fetch_naver_hynix, 1, 6),    # 10s / 60s
    (S.fetch_usdkrw,      6, 6),    # 60s
    (S.fetch_usdhkd,     90, 90),   # 900s，联汇日频源
]

_stop = threading.Event()
_log_lock = threading.Lock()


def log(msg: str) -> None:
    with _log_lock:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}Z {msg}", flush=True)


def due_fetchers(rnd: int, korea_open: bool) -> list:
    """本轮该采哪些源。

    轮次由 slot_ts 推导而非内部计数器，服务重启后节奏不乱，
    慢变量始终落在整边界上。
    """
    out = []
    for fn, every_open, every_closed in TIERS:
        every = every_open if korea_open else every_closed
        if rnd % every == 0:
            out.append(fn)
    return out


def korea_is_open(now: float | None = None) -> bool:
    """KRX 09:00-15:30 KST，工作日，无午休。

    仅用于决定采样频率，不用于数据取舍——真实市场状态以 Naver
    响应里的 marketStatus 为准（本函数判断不了韩国节假日）。
    """
    t = time.gmtime((now if now is not None else time.time()) + 9 * 3600)   # UTC+9
    if t.tm_wday >= 5:
        return False
    mins = t.tm_hour * 60 + t.tm_min
    return 9 * 60 <= mins < 15 * 60 + 30


class BookRecorder:
    """富途 push 回调：盘口每次真实变动就记一笔。

    7709 盘口很活，旁录量会远大于 3030。价值在于给每个 10 秒格标上
    盘口新鲜度，并支撑"这个偏离能做多少钱"的深度分析。
    """

    def __init__(self, db_path: str):
        self.conn = store.connect(db_path)
        self.lock = threading.Lock()
        self.count = 0
        self.last: tuple | None = None

    def handle(self, data: dict) -> None:
        try:
            bids, asks = data.get("Bid") or [], data.get("Ask") or []
            if not bids or not asks:
                return
            row = (float(bids[0][0]), float(asks[0][0]),
                   float(bids[0][1]), float(asks[0][1]),
                   int(bids[0][2]), int(asks[0][2]))
            if row == self.last:            # 去重：只记真正变动
                return
            self.last = row
            with self.lock:
                store.write_book_tick(self.conn, time.time(), S.CODE_7709, *row)
                self.count += 1
        except Exception as e:
            log(f"[book] handler error: {type(e).__name__}: {e}")


def make_futu_ctx(recorder: BookRecorder):
    """连本地 OpenD 并挂盘口推送。失败返回 None，不阻塞其余数据源。

    连的是 goldmon-opend.service 那一个实例——不新起，
    因为 auto_hold_quote_right=1 会让两端互抢行情权限。
    """
    try:
        from futu import OpenQuoteContext, OrderBookHandlerBase, SubType, RET_OK

        class Handler(OrderBookHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                ret, data = super().on_recv_rsp(rsp_pb)
                if ret == RET_OK:
                    recorder.handle(data)
                return RET_OK, data

        ctx = OpenQuoteContext(host="127.0.0.1", port=11111)
        ctx.set_handler(Handler())
        ret, msg = ctx.subscribe([S.CODE_7709], [SubType.ORDER_BOOK],
                                 subscribe_push=True)
        if ret != RET_OK:
            log(f"[futu] subscribe failed: {msg}")
            ctx.close()
            return None
        log("[futu] connected, ORDER_BOOK push subscribed")
        return ctx
    except Exception as e:
        log(f"[futu] connect failed: {type(e).__name__}: {e}")
        return None


def collect_round(conn, futu_ctx, korea_open: bool) -> tuple[int, list]:
    """采一轮。所有 HTTP 源并发，单源失败不影响其他源。"""
    slot_ts = int(time.time() // SLOT_SEC * SLOT_SEC)
    rnd = slot_ts // SLOT_SEC
    due = due_fetchers(rnd, korea_open)
    readings: list = []

    if due:
        with ThreadPoolExecutor(max_workers=len(due)) as pool:
            futs = {pool.submit(f): f.__name__ for f in due}
            try:
                for fut in as_completed(futs, timeout=ROUND_BUDGET):
                    name = futs[fut]
                    try:
                        readings.extend(fut.result())
                    except Exception as e:
                        readings.append(S.Reading(
                            source=name, error=f"{type(e).__name__}: {e}"))
            except TimeoutError:
                # 超预算的源记 error，缺格好过拖垮整轮
                for fut, name in futs.items():
                    if not fut.done():
                        readings.append(S.Reading(source=name, error="round_timeout"))

    if futu_ctx is not None:
        readings.extend(S.fetch_futu_7709(futu_ctx))     # 本地网关，每轮都采
        if rnd % MARKET_STATE_EVERY == 0:
            readings.append(S.fetch_market_state(futu_ctx))
    else:
        for side in ("bid", "ask"):
            readings.append(S.Reading(source=f"futu_7709_{side}",
                                      error="no_futu_connection"))

    store.write_readings(conn, slot_ts, readings)
    return slot_ts, readings


def summarize(readings: list) -> str:
    ok = [r for r in readings if r.error is None and r.value is not None]
    bad = [r for r in readings if r.error]
    bits = [f"ok={len(ok)} err={len(bad)}"]

    def g(src):
        return next((r.value for r in ok if r.source == src), None)

    b, a = g("futu_7709_bid"), g("futu_7709_ask")
    if b and a:
        bits.append(f"7709={(a + b) / 2:.3f} sp={(a - b) / ((a + b) / 2) * 1e4:.1f}bps")
    hy, pc = g("naver_hynix_last"), g("naver_hynix_prev_close")
    if hy and pc:
        bits.append(f"hynix={hy:,.0f} ({(hy / pc - 1) * 100:+.2f}%)")
    if bad:
        bits.append("failed=" + ",".join(sorted({r.source for r in bad}))[:80])
    return "  ".join(bits)


def main() -> None:
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: _stop.set())

    conn = store.connect()
    store.init_db(conn)
    recorder = BookRecorder(store.DB_PATH)
    futu_ctx = make_futu_ctx(recorder)
    log(f"collector started, db={store.DB_PATH}, slot={SLOT_SEC}s")

    try:
        while not _stop.is_set():
            t0 = time.time()
            try:
                slot_ts, readings = collect_round(conn, futu_ctx, korea_is_open())
                log(f"slot={time.strftime('%H:%M:%S', time.gmtime(slot_ts))}Z "
                    f"({time.time() - t0:.1f}s)  {summarize(readings)}  "
                    f"ticks={recorder.count}")
            except Exception as e:
                log(f"round FAILED: {type(e).__name__}: {e}")

            if futu_ctx is None:            # 断线下一轮重连，其余源照常
                futu_ctx = make_futu_ctx(recorder)

            nxt = (time.time() // SLOT_SEC + 1) * SLOT_SEC
            while not _stop.is_set() and time.time() < nxt:
                _stop.wait(min(2.0, nxt - time.time()))
    finally:
        log("stopping...")
        if futu_ctx is not None:
            try:
                futu_ctx.close()
            except Exception:
                pass
        conn.close()
        log("stopped")


if __name__ == "__main__":
    main()
