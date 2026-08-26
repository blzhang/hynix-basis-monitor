import datetime as dt
import os
import tempfile

from collector import backfill, store

HKT = dt.timezone(dt.timedelta(hours=8))


def hkt_ts(date: str, hh: int, mm: int) -> int:
    d = dt.datetime.strptime(date, "%Y-%m-%d").replace(
        hour=hh, minute=mm, tzinfo=HKT)
    return int(d.timestamp())


def after(date: str, hh: int = 23, mm: int = 59) -> float:
    """一个"该日各市场都已收盘"的 now，供 build_daily_refs 用。"""
    return float(hkt_ts(date, hh, mm))


# ------------------------------------------------- 锚点：bar 的 ts 是起点

def test_锚点取1429那根的收盘而非1430那根():
    """Yahoo 1m bar 的 ts 是**起点**（实测港股当日首根 ts=09:30、末根 ts=16:08）。

    14:30 那一刻的价 = 14:29 那根的 close。
    取 14:30 那根的 close 等于取 14:31 的价，实测最大错 79.4bps ——
    是往返成本带宽度的 5.7 倍，"穿带"判断直接失效。
    """
    bars = [{"ts": hkt_ts("2026-08-25", 14, 28), "c": 37.60},
            {"ts": hkt_ts("2026-08-25", 14, 29), "c": 37.78},   # ← 14:30 的真值
            {"ts": hkt_ts("2026-08-25", 14, 30), "c": 37.48},   # ← 这是 14:31 的价
            {"ts": hkt_ts("2026-08-25", 14, 31), "c": 37.40}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") == 37.78


def test_没有1429那根时取之前最近的():
    # 缺 bar 在薄分钟很常见，不能因此丢掉整天的锚点
    bars = [{"ts": hkt_ts("2026-08-25", 14, 26), "c": 37.05},
            {"ts": hkt_ts("2026-08-25", 14, 27), "c": 37.11},
            {"ts": hkt_ts("2026-08-25", 14, 33), "c": 37.50}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") == 37.11


def test_当天完全无bar返回None():
    bars = [{"ts": hkt_ts("2026-08-24", 14, 29), "c": 1.0}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") is None


def test_不会向后取():
    """向后取会把韩国收盘后的裸奔段行情混进基准，正是本口径要隔离的东西。"""
    bars = [{"ts": hkt_ts("2026-08-25", 15, 0), "c": 99.0}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") is None


def test_陈旧度上限_不拿早盘价冒充锚点():
    """当日数据断在早盘时宁可给 None。实测曾把 14:05 的价当成 14:30 的锚点。"""
    bars = [{"ts": hkt_ts("2026-08-26", 9, 30), "c": 30.10},
            {"ts": hkt_ts("2026-08-26", 9, 31), "c": 30.20}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-26") is None
    # 20 分钟内的仍然接受
    bars.append({"ts": hkt_ts("2026-08-26", 14, 15), "c": 38.10})
    assert backfill.hk_price_at_krx_close(bars, "2026-08-26") == 38.10


# --------------------------------------------------- 收盘：含收市竞价

def test_1m兜底收盘包含收市竞价():
    """HKEX 官方收盘价来自 16:00-16:10 的收市竞价。截在 16:00 会漏掉，
    实测 2026-08-25 的 16:08 那根成交 34 万股、差 21.5bps。"""
    bars = [{"ts": hkt_ts("2026-08-25", 15, 59), "c": 37.16},
            {"ts": hkt_ts("2026-08-25", 16, 8), "c": 37.24}]
    assert backfill.hk_close_from_1m(bars, "2026-08-25") == 37.24


# ------------------------------------------- 未收盘的 partial bar 必须跳过

def test_跳过尚未收盘的当日日线():
    """Yahoo 对进行中的交易日返回 partial bar。把它写成官方收盘，
    次日整个口径 O 的分母就是错的。实测回补跑在 14:0x 时，
    krx_close[今天] 被写成了 14:00 的现价（KRX 14:30 才收）。"""
    d = "2026-08-26"
    now = float(hkt_ts(d, 14, 5))          # KRX(14:30) 与 HKEX(16:00) 都还没收
    refs = backfill.build_daily_refs(
        bars_7709_1m=[{"ts": hkt_ts(d, 13, 0), "c": 38.10}],
        bars_7709_1d=[{"ts": hkt_ts(d, 9, 30), "o": 37.9, "c": 38.12}],
        bars_hynix_1d=[{"ts": hkt_ts(d, 9, 0), "o": 1_690_000, "c": 1_702_000}],
        now=now)
    assert refs == []


def test_收盘后才写入():
    d = "2026-08-25"
    refs = backfill.build_daily_refs(
        bars_7709_1m=[{"ts": hkt_ts(d, 14, 29), "c": 37.78}],
        bars_7709_1d=[{"ts": hkt_ts(d, 9, 30), "o": 37.0, "c": 37.30}],
        bars_hynix_1d=[{"ts": hkt_ts(d, 9, 0), "o": 1_660_000, "c": 1_678_000}],
        now=after(d))
    kinds = {(r["symbol"], r["ref_kind"]): r["value"] for r in refs}
    assert kinds[("7709.HK", "hk_at_krx_close")] == 37.78
    assert kinds[("7709.HK", "hkex_close")] == 37.30
    assert kinds[("000660.KS", "krx_close")] == 1_678_000
    assert kinds[("000660.KS", "krx_open")] == 1_660_000    # 裸奔段散点要开盘价
    assert all(r["origin"].startswith("yahoo") for r in refs)


def test_韩国已收但港股未收时只写韩国腿():
    """14:30–16:00 之间跑回补：KRX 已收、HKEX 未收。
    韩国锚点成立，港股官方收盘还不成立。"""
    d = "2026-08-26"
    refs = backfill.build_daily_refs(
        bars_7709_1m=[{"ts": hkt_ts(d, 14, 29), "c": 38.10}],
        bars_7709_1d=[{"ts": hkt_ts(d, 9, 30), "o": 37.9, "c": 38.12}],
        bars_hynix_1d=[{"ts": hkt_ts(d, 9, 0), "o": 1_690_000, "c": 1_702_000}],
        now=float(hkt_ts(d, 15, 0)))
    kinds = {(r["symbol"], r["ref_kind"]) for r in refs}
    assert ("7709.HK", "hk_at_krx_close") in kinds
    assert ("000660.KS", "krx_close") in kinds
    assert ("7709.HK", "hkex_close") not in kinds       # HKEX 还没收


def test_daily_ref可直接写库且幂等():
    d = tempfile.mkdtemp()
    conn = store.connect(os.path.join(d, "t.db"))
    store.init_db(conn)
    refs = backfill.build_daily_refs(
        bars_7709_1m=[{"ts": hkt_ts("2026-08-25", 14, 29), "c": 37.78}],
        bars_7709_1d=[{"ts": hkt_ts("2026-08-25", 9, 30), "o": 37.0, "c": 37.30}],
        bars_hynix_1d=[{"ts": hkt_ts("2026-08-25", 9, 0), "o": 1_660_000,
                        "c": 1_678_000}],
        now=after("2026-08-25"))
    assert store.upsert_daily_ref(conn, refs) == 4
    assert store.upsert_daily_ref(conn, refs) == 0
    conn.close()


def test_日线缺根时用1m兜底():
    d = "2026-08-25"
    refs = backfill.build_daily_refs(
        bars_7709_1m=[{"ts": hkt_ts(d, 14, 29), "c": 37.78},
                      {"ts": hkt_ts(d, 16, 8), "c": 37.24}],
        bars_7709_1d=[],                      # Yahoo 实测会缺根
        bars_hynix_1d=[],
        now=after(d))
    got = {(r["ref_kind"], r["origin"]): r["value"] for r in refs}
    assert got[("hkex_close", "yahoo_1m_fallback")] == 37.24


def test_回补幂等():
    d = tempfile.mkdtemp()
    conn = store.connect(os.path.join(d, "t.db"))
    store.init_db(conn)
    rows = [{"ts": 100, "symbol": "7709.HK", "interval": "1d",
             "o": 1, "h": 2, "l": 1, "c": 1.5, "v": 5, "origin": "yahoo"}]
    store.upsert_bars(conn, rows)
    assert store.upsert_bars(conn, rows) == 0
    conn.close()
