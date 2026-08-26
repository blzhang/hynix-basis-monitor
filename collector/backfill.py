"""Yahoo 历史回补。

回补的意义：7709 上市于 2025-10-16，Yahoo 日线可回溯到 2025-11-10
（约 195 个交易日），1m 线约 7 天。有了它，看板上线当天就有内容，
不用等自采攒够样本。

铁律：回补数据写 bars 表，origin='yahoo'，绝不混进 snapshots。
分辨率（1m vs 10s）、时间戳语义（bar 起点 vs 采集时刻）、
价格类型（成交 OHLC vs 盘口中价）三者都与自采不同。
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import sources as S       # noqa: E402
from collector import store              # noqa: E402

HKT = dt.timezone(dt.timedelta(hours=8))
KRX_CLOSE_HKT = (14, 30)      # KRX 15:30 KST = 14:30 HKT，产品 NAV 的真实重置点
HK_CLOSE_HKT = (16, 0)        # HKEX 持续交易结束
# HKEX 官方收盘价来自 16:00-16:10 的收市竞价（CAS）。1m 兜底若截在 16:00
# 会漏掉竞价成交——实测 2026-08-25 的 16:08 那根成交 34 万股、价格差 21.5bps。
HK_CAS_END_HKT = (16, 15)


def _hkt_date(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, HKT).strftime("%Y-%m-%d")


# 锚点允许的最大陈旧度：当日 bar 断在很早时，不能拿早盘的价冒充 14:30 的锚点
MAX_ANCHOR_STALE_SEC = 20 * 60


def _last_close_before(bars_1m: list[dict], trade_date: str, hh: int, mm: int,
                       max_stale_sec: float | None = MAX_ANCHOR_STALE_SEC):
    """当日 hh:mm HKT **之前**最后一根 bar 的收盘，即该时刻的价。

    **Yahoo 1m bar 的 ts 是起点**（实测：港股当日首根 ts=09:30、末根 ts=16:08）。
    所以 14:30 那一刻的价是 **14:29 那根的 close**，不是 14:30 那根的 close
    ——后者是 14:31 的价。这个差别实测最大 79.4bps，是成本带宽度的 5.7 倍。
    用严格小于，不是小于等于。

    max_stale_sec 是陈旧度上限：当日数据断在很早时宁可返回 None，
    也不能拿早盘的价冒充锚点。
    """
    cutoff = dt.datetime.strptime(trade_date, "%Y-%m-%d").replace(
        hour=hh, minute=mm, tzinfo=HKT).timestamp()
    best = None
    for b in bars_1m:
        if _hkt_date(b["ts"]) != trade_date:
            continue
        if b["ts"] < cutoff and (best is None or b["ts"] > best["ts"]):
            best = b
    if best is None:
        return None
    # bar 的 close 落在其起点后 60 秒
    if max_stale_sec is not None and cutoff - (best["ts"] + 60) > max_stale_sec:
        return None
    return float(best["c"])


def hk_price_at_krx_close(bars_1m: list[dict], trade_date: str) -> float | None:
    """口径 K 的锚点：7709 在韩国收盘那一刻（14:30 HKT）的价。

    绝不向后取：那会把韩国收盘后的裸奔段行情混进基准里，
    正是本口径要隔离的东西。
    """
    return _last_close_before(bars_1m, trade_date, *KRX_CLOSE_HKT)


def hk_close_from_1m(bars_1m: list[dict], trade_date: str) -> float | None:
    """当日收盘（含 16:00-16:10 收市竞价）的 1m 兜底值，用来补日线缺口。

    截止取 CAS 结束之后，否则会漏掉竞价成交——而 HKEX 的官方收盘价
    正是竞价定出来的。这里放宽陈旧度上限：日线缺根时有总比没有好，
    而且当日只要收过盘就一定有 15:59 那根。
    """
    return _last_close_before(bars_1m, trade_date, *HK_CAS_END_HKT,
                              max_stale_sec=90 * 60)


def _market_closed(trade_date: str, close_hkt: tuple[int, int], now: float) -> bool:
    """该交易日的收盘时刻是否已过。

    Yahoo 对进行中的交易日会返回一根 partial bar，把它当官方收盘写进
    daily_ref，次日整个口径 O 的分母就是错的。实测回补跑在 14:0x HKT 时，
    krx_close[今天] 被写成了 14:00 的现价（KRX 14:30 才收）。
    """
    hh, mm = close_hkt
    ts = dt.datetime.strptime(trade_date, "%Y-%m-%d").replace(
        hour=hh, minute=mm, tzinfo=HKT).timestamp()
    return now >= ts


def build_daily_refs(bars_7709_1m: list[dict], bars_7709_1d: list[dict],
                     bars_hynix_1d: list[dict],
                     now: float | None = None) -> list[dict]:
    """四种日基准锚点。固化进 daily_ref，避免每次重算历史都回溯扫描。

    尚未收盘的交易日一律跳过——宁可当天没有锚点（分析层会从窗口内数据
    自行推导），也不能写入 partial bar 冒充官方收盘。
    """
    now = time.time() if now is None else now
    refs: list[dict] = []
    dates = {_hkt_date(b["ts"]) for b in bars_7709_1m}
    for d in sorted(dates):
        if not _market_closed(d, KRX_CLOSE_HKT, now):
            continue                      # 韩国还没收盘，锚点还不成立
        v = hk_price_at_krx_close(bars_7709_1m, d)
        if v is not None:
            refs.append({"trade_date": d, "symbol": S.SYM_7709,
                         "ref_kind": "hk_at_krx_close", "value": v,
                         "ccy": S.HKD_SHARE, "origin": "yahoo"})

    # Yahoo 的日线会缺根（实测 7709.HK 缺 2026-08-25，而同日 1m 线与正股日线都有）。
    # 缺口会让"取上一交易日收盘"静默回退到更早的日子，口径 O 直接错 200+bps。
    # 所以有 1m 数据的日子一律用 1m 末根兜底，日线优先。
    have_1d = {_hkt_date(b["ts"]) for b in bars_7709_1d}
    for d in sorted(dates - have_1d):
        if not _market_closed(d, HK_CAS_END_HKT, now):
            continue
        v = hk_close_from_1m(bars_7709_1m, d)
        if v is not None:
            refs.append({"trade_date": d, "symbol": S.SYM_7709,
                         "ref_kind": "hkex_close", "value": v,
                         "ccy": S.HKD_SHARE, "origin": "yahoo_1m_fallback"})
    for b in bars_7709_1d:
        d = _hkt_date(b["ts"])
        if not _market_closed(d, HK_CAS_END_HKT, now):
            continue                      # partial 日线，不是官方收盘
        refs.append({"trade_date": d, "symbol": S.SYM_7709,
                     "ref_kind": "hkex_close", "value": float(b["c"]),
                     "ccy": S.HKD_SHARE, "origin": "yahoo"})
    for b in bars_hynix_1d:
        d = _hkt_date(b["ts"])
        if not _market_closed(d, KRX_CLOSE_HKT, now):
            continue
        refs.append({"trade_date": d, "symbol": S.SYM_HYNIX,
                     "ref_kind": "krx_close", "value": float(b["c"]),
                     "ccy": S.KRW_SHARE, "origin": "yahoo"})
        # 开盘价单独存：裸奔段散点要的是"次日**开盘**跳空"，
        # 用次日收盘会把次日一整天的行情算进去——实测 6 天里 3 天符号相反。
        if b.get("o") is not None:
            refs.append({"trade_date": d, "symbol": S.SYM_HYNIX,
                         "ref_kind": "krx_open", "value": float(b["o"]),
                         "ccy": S.KRW_SHARE, "origin": "yahoo"})
    return refs


# (symbol, interval, range)
_JOBS_INCR = [
    (S.SYM_7709,   "1m", "5d"),
    (S.SYM_HYNIX,  "1m", "5d"),
    (S.SYM_USDKRW, "1m", "5d"),
    (S.SYM_USDHKD, "1m", "5d"),
    (S.SYM_7709,   "1d", "1mo"),
    (S.SYM_HYNIX,  "1d", "1mo"),
    (S.SYM_USDKRW, "1d", "1mo"),
    (S.SYM_USDHKD, "1d", "1mo"),
]
_JOBS_FULL = [
    (S.SYM_7709,   "1m", "7d"),
    (S.SYM_HYNIX,  "1m", "7d"),
    (S.SYM_USDKRW, "1m", "7d"),
    (S.SYM_USDHKD, "1m", "7d"),
    (S.SYM_7709,   "1d", "2y"),
    (S.SYM_HYNIX,  "1d", "2y"),
    (S.SYM_USDKRW, "1d", "2y"),
    (S.SYM_USDHKD, "1d", "2y"),
]


def run(conn, full: bool = False) -> str:
    jobs = _JOBS_FULL if full else _JOBS_INCR
    got: dict[tuple[str, str], list[dict]] = {}
    added = 0
    msgs = []
    for sym, iv, rng in jobs:
        try:
            rows = S.parse_yahoo_bars(S.fetch_yahoo_chart(sym, iv, rng), sym, iv)
            got[(sym, iv)] = rows
            added += store.upsert_bars(conn, rows)
            msgs.append(f"{sym}/{iv}:{len(rows)}")
        except Exception as e:
            msgs.append(f"{sym}/{iv}:ERR({type(e).__name__})")
        time.sleep(0.4)      # 对 Yahoo 客气一点，别把免费接口打出问题

    refs = build_daily_refs(got.get((S.SYM_7709, "1m"), []),
                            got.get((S.SYM_7709, "1d"), []),
                            got.get((S.SYM_HYNIX, "1d"), []))
    n_ref = store.upsert_daily_ref(conn, refs) if refs else 0
    return f"bars+{added} refs {len(refs)}(new {n_ref})  " + " ".join(msgs)


def main() -> None:
    conn = store.connect()
    store.init_db(conn)
    print(run(conn, full="--full" in sys.argv), flush=True)
    conn.close()


if __name__ == "__main__":
    main()
