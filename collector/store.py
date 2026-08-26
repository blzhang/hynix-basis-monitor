"""SQLite 存储层。采集器与回补器共用。

schema 设计要点
  - 长表而非宽表：加一个数据源不改 schema，缺一个源不产生空列
  - slot_ts（对齐格）与 ts（实际采集时刻）分开存，才能事后审计对齐误差
  - age_sec 是关键字段：本项目两条腿来自两个互不相干的时间戳域
    （富途 OpenD 与 Naver），不带新鲜度标注的 basis 数字无法解释
  - bars 与 snapshots 分表：回补数据的分辨率（1m vs 10s）、时间戳语义
    （bar 起点 vs 采集时刻）、价格类型（成交 OHLC vs 盘口中价）
    三者都与自采不同，混表就是给自己挖坑
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("HYNIXMON_DB", os.path.join(_REPO, "data", "hynixmon.db"))


def connect(path: str = DB_PATH) -> sqlite3.Connection:
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)      # 首次运行时 data/ 尚不存在
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")    # push 线程与主线程并发写
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS snapshots (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        slot_ts   INTEGER NOT NULL,
        ts        REAL    NOT NULL,
        source    TEXT    NOT NULL,
        value     REAL,
        ccy       TEXT,
        source_ts REAL,
        age_sec   REAL,
        meta      TEXT,
        error     TEXT
    );
    CREATE INDEX IF NOT EXISTS ix_snap_slot   ON snapshots(slot_ts);
    CREATE INDEX IF NOT EXISTS ix_snap_source ON snapshots(source, slot_ts);

    CREATE TABLE IF NOT EXISTS book_ticks (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         REAL NOT NULL,
        code       TEXT NOT NULL,
        bid        REAL, ask        REAL,
        bid_vol    REAL, ask_vol    REAL,
        bid_orders INTEGER, ask_orders INTEGER
    );
    CREATE INDEX IF NOT EXISTS ix_tick_ts ON book_ticks(ts);

    CREATE TABLE IF NOT EXISTS bars (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts       INTEGER NOT NULL,
        symbol   TEXT NOT NULL,
        interval TEXT NOT NULL,
        o REAL, h REAL, l REAL, c REAL, v REAL,
        origin   TEXT NOT NULL,
        UNIQUE(symbol, interval, ts)
    );
    CREATE INDEX IF NOT EXISTS ix_bars ON bars(symbol, interval, ts);

    CREATE TABLE IF NOT EXISTS daily_ref (
        trade_date TEXT NOT NULL,
        symbol     TEXT NOT NULL,
        ref_kind   TEXT NOT NULL,
        value      REAL,
        ccy        TEXT,
        origin     TEXT,
        PRIMARY KEY(trade_date, symbol, ref_kind)
    );
    """)
    conn.commit()


def write_readings(conn: sqlite3.Connection, slot_ts: int, readings: list) -> None:
    rows = []
    for r in readings:
        ts = time.time()
        age = (ts - r.source_ts) if r.source_ts else None
        rows.append((slot_ts, ts, r.source, r.value, r.ccy, r.source_ts, age,
                     json.dumps(r.meta, ensure_ascii=False) if r.meta else None,
                     r.error))
    conn.executemany(
        "INSERT INTO snapshots(slot_ts,ts,source,value,ccy,source_ts,age_sec,meta,error)"
        " VALUES(?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()


def write_book_tick(conn: sqlite3.Connection, ts: float, code: str, bid, ask,
                    bid_vol, ask_vol, bid_orders, ask_orders) -> None:
    conn.execute(
        "INSERT INTO book_ticks(ts,code,bid,ask,bid_vol,ask_vol,bid_orders,ask_orders)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (ts, code, bid, ask, bid_vol, ask_vol, bid_orders, ask_orders))
    conn.commit()


def upsert_bars(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """幂等写入历史 bar，返回新增行数。回补可以随便重跑。"""
    if not rows:
        return 0
    before = conn.execute("SELECT count(*) FROM bars").fetchone()[0]
    conn.executemany(
        "INSERT OR IGNORE INTO bars(ts,symbol,interval,o,h,l,c,v,origin)"
        " VALUES(:ts,:symbol,:interval,:o,:h,:l,:c,:v,:origin)", rows)
    conn.commit()
    return conn.execute("SELECT count(*) FROM bars").fetchone()[0] - before


def upsert_daily_ref(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """日基准锚点。用 REPLACE：口径重算时要能覆盖旧值。"""
    if not rows:
        return 0
    before = conn.execute("SELECT count(*) FROM daily_ref").fetchone()[0]
    conn.executemany(
        "INSERT OR REPLACE INTO daily_ref(trade_date,symbol,ref_kind,value,ccy,origin)"
        " VALUES(:trade_date,:symbol,:ref_kind,:value,:ccy,:origin)", rows)
    conn.commit()
    return conn.execute("SELECT count(*) FROM daily_ref").fetchone()[0] - before
