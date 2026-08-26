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
HK_CLOSE_HKT = (16, 0)        # HKEX 收盘


def _hkt_date(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, HKT).strftime("%Y-%m-%d")


def hk_price_at_krx_close(bars_1m: list[dict], trade_date: str) -> float | None:
    """口径 K 的锚点：7709 在韩国收盘那一刻（14:30 HKT）的价。

    找不到正好 14:30 的 bar 就取之前最近的一根——薄分钟缺 bar 很常见，
    不能因此丢掉整天的锚点。但绝不向后取：那会把韩国收盘后的
    裸奔段行情混进基准里，正是本口径要隔离的东西。
    """
    hh, mm = KRX_CLOSE_HKT
    cutoff = dt.datetime.strptime(trade_date, "%Y-%m-%d").replace(
        hour=hh, minute=mm, tzinfo=HKT).timestamp()
    best = None
    for b in bars_1m:
        if _hkt_date(b["ts"]) != trade_date:
            continue
        if b["ts"] <= cutoff and (best is None or b["ts"] > best["ts"]):
            best = b
    return float(best["c"]) if best else None


def hk_close_from_1m(bars_1m: list[dict], trade_date: str) -> float | None:
    """当日 16:00 HKT 前最后一根 1m bar 的收盘，用来补日线缺口。"""
    cutoff = dt.datetime.strptime(trade_date, "%Y-%m-%d").replace(
        hour=HK_CLOSE_HKT[0], minute=HK_CLOSE_HKT[1], tzinfo=HKT).timestamp()
    best = None
    for b in bars_1m:
        if _hkt_date(b["ts"]) != trade_date:
            continue
        if b["ts"] <= cutoff and (best is None or b["ts"] > best["ts"]):
            best = b
    return float(best["c"]) if best else None


def build_daily_refs(bars_7709_1m: list[dict], bars_7709_1d: list[dict],
                     bars_hynix_1d: list[dict]) -> list[dict]:
    """三种日基准锚点。固化进 daily_ref，避免每次重算历史都回溯扫描。"""
    refs: list[dict] = []
    dates = {_hkt_date(b["ts"]) for b in bars_7709_1m}
    for d in sorted(dates):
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
        v = hk_close_from_1m(bars_7709_1m, d)
        if v is not None:
            refs.append({"trade_date": d, "symbol": S.SYM_7709,
                         "ref_kind": "hkex_close", "value": v,
                         "ccy": S.HKD_SHARE, "origin": "yahoo_1m_fallback"})
    for b in bars_7709_1d:
        refs.append({"trade_date": _hkt_date(b["ts"]), "symbol": S.SYM_7709,
                     "ref_kind": "hkex_close", "value": float(b["c"]),
                     "ccy": S.HKD_SHARE, "origin": "yahoo"})
    for b in bars_hynix_1d:
        refs.append({"trade_date": _hkt_date(b["ts"]), "symbol": S.SYM_HYNIX,
                     "ref_kind": "krx_close", "value": float(b["c"]),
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
