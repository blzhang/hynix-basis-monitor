import os
import tempfile
from dataclasses import dataclass, field

import pytest

from collector import store


@dataclass
class R:
    source: str
    value: float | None = None
    ccy: str | None = None
    source_ts: float | None = None
    meta: dict = field(default_factory=dict)
    error: str | None = None


@pytest.fixture
def conn():
    d = tempfile.mkdtemp()
    c = store.connect(os.path.join(d, "t.db"))
    store.init_db(c)
    yield c
    c.close()


def test_init_db_可重复执行(conn):
    store.init_db(conn)   # 第二次不应报错
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"snapshots", "book_ticks", "bars", "daily_ref"} <= names


def test_write_readings_记录age_sec(conn):
    store.write_readings(conn, 1000, [R("s1", 1.5, "KRW", source_ts=990.0)])
    row = conn.execute("SELECT source, value, ccy, age_sec FROM snapshots").fetchone()
    assert row[0] == "s1" and row[1] == 1.5 and row[2] == "KRW"
    assert row[3] is not None and row[3] > 0     # ts - source_ts


def test_没有source_ts时age为None(conn):
    store.write_readings(conn, 1000, [R("s1", 1.5, "KRW")])
    assert conn.execute("SELECT age_sec FROM snapshots").fetchone()[0] is None


def test_失败读数也入库(conn):
    store.write_readings(conn, 1000, [R("s1", error="boom")])
    row = conn.execute("SELECT value, error FROM snapshots").fetchone()
    assert row[0] is None and row[1] == "boom"


def test_upsert_bars幂等(conn):
    rows = [{"ts": 100, "symbol": "7709.HK", "interval": "1m",
             "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10, "origin": "yahoo"}]
    assert store.upsert_bars(conn, rows) == 1
    assert store.upsert_bars(conn, rows) == 0
    assert conn.execute("SELECT count(*) FROM bars").fetchone()[0] == 1


def test_upsert_bars同symbol不同interval互不覆盖(conn):
    base = {"ts": 100, "symbol": "7709.HK", "o": 1, "h": 2, "l": 0.5,
            "c": 1.5, "v": 10, "origin": "yahoo"}
    store.upsert_bars(conn, [{**base, "interval": "1m"}])
    store.upsert_bars(conn, [{**base, "interval": "1d"}])
    assert conn.execute("SELECT count(*) FROM bars").fetchone()[0] == 2


def test_upsert_daily_ref幂等且可更新值(conn):
    r = {"trade_date": "2026-08-25", "symbol": "7709.HK",
         "ref_kind": "hk_at_krx_close", "value": 37.24, "ccy": "HKD", "origin": "yahoo"}
    assert store.upsert_daily_ref(conn, [r]) == 1
    store.upsert_daily_ref(conn, [{**r, "value": 37.30}])
    got = conn.execute("SELECT value FROM daily_ref").fetchone()[0]
    assert got == 37.30
    assert conn.execute("SELECT count(*) FROM daily_ref").fetchone()[0] == 1


def test_book_tick写入(conn):
    store.write_book_tick(conn, 1.0, "HK.07709", 38.44, 38.46, 12100, 14400, 2, 5)
    row = conn.execute("SELECT code, bid, ask, bid_orders FROM book_ticks").fetchone()
    assert row == ("HK.07709", 38.44, 38.46, 2)
