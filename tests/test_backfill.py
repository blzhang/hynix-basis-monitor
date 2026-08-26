import datetime as dt
import os
import tempfile

from collector import backfill, store


def hkt_ts(date: str, hh: int, mm: int) -> int:
    d = dt.datetime.strptime(date, "%Y-%m-%d").replace(
        hour=hh, minute=mm, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return int(d.timestamp())


def test_取14点30那根bar():
    bars = [{"ts": hkt_ts("2026-08-25", 14, 29), "c": 37.10},
            {"ts": hkt_ts("2026-08-25", 14, 30), "c": 37.24},
            {"ts": hkt_ts("2026-08-25", 14, 31), "c": 37.40}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") == 37.24


def test_没有1430那根时取之前最近的():
    # 缺 bar 在薄分钟很常见，不能因此丢掉整天的锚点
    bars = [{"ts": hkt_ts("2026-08-25", 14, 26), "c": 37.05},
            {"ts": hkt_ts("2026-08-25", 14, 28), "c": 37.11},
            {"ts": hkt_ts("2026-08-25", 14, 33), "c": 37.50}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") == 37.11


def test_当天完全无bar返回None():
    bars = [{"ts": hkt_ts("2026-08-24", 14, 30), "c": 1.0}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") is None


def test_不会误取14点30之后的价():
    """向后取会把韩国收盘后的裸奔段行情混进基准，正是本口径要隔离的东西。"""
    bars = [{"ts": hkt_ts("2026-08-25", 15, 0), "c": 99.0}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") is None


def test_不会跨日取():
    bars = [{"ts": hkt_ts("2026-08-24", 14, 30), "c": 1.0},
            {"ts": hkt_ts("2026-08-25", 10, 0), "c": 2.0}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") == 2.0


def test_build_daily_refs产出三种锚点():
    d = "2026-08-25"
    refs = backfill.build_daily_refs(
        bars_7709_1m=[{"ts": hkt_ts(d, 14, 30), "c": 37.24}],
        bars_7709_1d=[{"ts": hkt_ts(d, 16, 0), "c": 37.30}],
        bars_hynix_1d=[{"ts": hkt_ts(d, 15, 30), "c": 1_678_000}],
    )
    kinds = {(r["symbol"], r["ref_kind"]): r["value"] for r in refs}
    assert kinds[("7709.HK", "hk_at_krx_close")] == 37.24
    assert kinds[("7709.HK", "hkex_close")] == 37.30
    assert kinds[("000660.KS", "krx_close")] == 1_678_000
    assert all(r["origin"] == "yahoo" for r in refs)


def test_daily_ref可直接写库且幂等():
    d = tempfile.mkdtemp()
    conn = store.connect(os.path.join(d, "t.db"))
    store.init_db(conn)
    refs = backfill.build_daily_refs(
        bars_7709_1m=[{"ts": hkt_ts("2026-08-25", 14, 30), "c": 37.24}],
        bars_7709_1d=[{"ts": hkt_ts("2026-08-25", 16, 0), "c": 37.30}],
        bars_hynix_1d=[{"ts": hkt_ts("2026-08-25", 15, 30), "c": 1_678_000}],
    )
    assert store.upsert_daily_ref(conn, refs) == 3
    assert store.upsert_daily_ref(conn, refs) == 0
    conn.close()


def test_回补幂等():
    d = tempfile.mkdtemp()
    conn = store.connect(os.path.join(d, "t.db"))
    store.init_db(conn)
    rows = [{"ts": 100, "symbol": "7709.HK", "interval": "1d",
             "o": 1, "h": 2, "l": 1, "c": 1.5, "v": 5, "origin": "yahoo"}]
    store.upsert_bars(conn, rows)
    assert store.upsert_bars(conn, rows) == 0
    conn.close()
