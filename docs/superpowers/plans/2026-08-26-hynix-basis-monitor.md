# hynix-basis-monitor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 10 秒级监控港股单股杠杆产品 7709.HK 与正股 SK 海力士 000660.KS 的基差，落库、统计、出可视化看板，并部署到 shadowjacob.shop/7709。

**Architecture:** 采集层只取原始值不做任何换算，原始值/币种/源时间戳原样入 SQLite 长表；口径换算（日基准、汇率、杠杆倍数、成本费率）全部留在分析层，保证调口径不用重采数据。历史用 Yahoo 一次性回补进独立的 `bars` 表，与自采数据严格分表。看板是零依赖静态页，按容器真实像素宽绘制原生 SVG。

**Tech Stack:** Python 3.12（标准库 urllib/sqlite3 采集，pandas/numpy 分析）、futu-api 10.10.7008（OpenD 网关）、pytest、原生 HTML/CSS/JS + SVG、systemd、nginx。

## Global Constraints

- **采集层禁止单位换算。** `sources.py` 只产出 `Reading(source, value, ccy, source_ts, meta, error)`，任何 `/fx`、`*k`、`*2` 都是分析层的事。
- **任一数据源失败绝不中断整轮。** 记 `error` 入库，缺格好过停机。
- **所有网络调用强制显式超时。** `urllib` 传 `timeout=`，遵循 `~/.claude/CLAUDE.md` 全局约定。HTTP 超时统一 12 秒，单轮采集预算 8 秒。
- **不新起 OpenD 实例。** 复用 Vultr 上已运行的 `goldmon-opend.service`（`127.0.0.1:11111`）。`auto_hold_quote_right=1` 会导致两端互抢行情权限。
- **杠杆倍数常量 `LEVERAGE = 2.0`**，出现在 `analyze.py`，不硬编码进其它模块。
- **7709 免印花税**（ETP 豁免，已由 HKEX List of Securities 核对）。`stamp_duty_rate = 0.0`。
- **回补数据与自采数据分表。** `bars.origin` 取值 `'yahoo'`，`snapshots` 只装自采。页面必须标注哪段是回补。
- **富途费率以 spec 的表格为唯一真源**，写进 `costs.py` 的 dataclass 默认值，不散落在别处。
- **移动端优先。** 任何图表都不得产生横向滚动；SVG 按容器 `getBoundingClientRect().width` 的真实像素绘制并在 resize 时重绘；所有交互必须同时支持 pointer 与 touch。
- 代码注释用中文，与 `gold-basis-monitor` 保持一致的口吻：解释"为什么"而不是"是什么"。

---

## File Structure

| 文件 | 职责 |
|---|---|
| `collector/costs.py` | 富途费率模型。纯函数，无 IO，无网络。 |
| `collector/store.py` | SQLite schema + 读写。`collect.py` 与 `backfill.py` 共用。 |
| `collector/sources.py` | 数据源适配层，每源一函数，只取原始值。 |
| `collector/collect.py` | 分层采样主循环 + 7709 盘口 push 旁录。 |
| `collector/backfill.py` | Yahoo 历史回补，写 `bars` 与 `daily_ref`。 |
| `collector/analyze.py` | 口径换算 + 统计报告。只读库。 |
| `collector/export_web.py` | 导出看板 JSON，复用 `analyze` 口径。 |
| `web/index.html` | 页面结构。 |
| `web/style.css` | 样式，含移动端断点。 |
| `web/chart.js` | SVG 绘图原语（折线、散点、坐标轴、tooltip）。 |
| `web/app.js` | 取数、状态、渲染编排。 |
| `tests/` | pytest 测试。 |
| `deploy/` | systemd units + nginx 片段。 |
| `README.md` | 项目文档。 |

`store.py` 从 `gold-basis-monitor` 的 `collect.py` 里独立出来，因为这次有两个写库入口（采集器与回补器）。

---

### Task 1: 项目骨架与富途费率模型

**Files:**
- Create: `requirements.txt`, `collector/__init__.py`, `collector/costs.py`, `tests/__init__.py`
- Test: `tests/test_costs.py`

**Interfaces:**
- Consumes: 无
- Produces:
  - `HKFees` / `KRFees` frozen dataclass，字段见下
  - `tiered_platform_fee(monthly_order_index: int) -> float`
  - `hk_side_cost(notional_hkd: float, side: str, fees: HKFees, platform_fee: float | None = None) -> float`
  - `kr_side_cost(notional_krw: float, side: str, fees: KRFees, platform_fee: float | None = None) -> float`
  - `spread_cost_bps(bid: float, ask: float) -> float`
  - `single_leg_roundtrip_bps(notional_hkd, bid, ask, fees=HKFees(), platform_fee=None, taker=True) -> float`
  - `two_leg_roundtrip_bps(notional_hkd, hk_bid, hk_ask, kr_bid, kr_ask, krw_per_hkd, hk_fees=HKFees(), kr_fees=KRFees(), leverage=2.0, taker=True) -> float`

  `side` 取 `'buy'` / `'sell'`。所有 `*_bps` 返回**往返**成本，单位 bps。

- [ ] **Step 1: 建骨架文件**

```bash
cd ~/Documents/Claude/Projects/hynix-basis-monitor
mkdir -p collector tests web deploy data
touch collector/__init__.py tests/__init__.py
cat > requirements.txt <<'EOF'
# 采集器只用标准库（urllib/sqlite3/json）；以下为分析、富途与测试依赖
pandas>=2.0
numpy>=1.24
futu-api>=10.10      # 仅 7709.HK 盘口需要；不采港股可省略
pytest>=8.0          # 开发依赖
EOF
```

- [ ] **Step 2: 写失败测试**

`tests/test_costs.py`：

```python
"""富途费率模型测试。

每个数字都来自 spec 的费率表（2026-08-26 抓自富途证券香港帮助中心），
这里用手算值钉死，费率一改测试就红——这是刻意的。
"""
import pytest
from collector.costs import (
    HKFees, KRFees, tiered_platform_fee, hk_side_cost, kr_side_cost,
    spread_cost_bps, single_leg_roundtrip_bps, two_leg_roundtrip_bps,
)


def test_hk_side_cost_50万名义():
    # 佣金 150 + 交收 21 + 交易费 28.25 + 证监会 13.5 + 财汇局 0.75 + 平台费 15
    assert hk_side_cost(500_000, "buy", HKFees()) == pytest.approx(228.5)


def test_hk_买卖两边成本相同_因为ETP免印花税():
    # 印花税是唯一买卖不对称的项，ETP 豁免后两边必须相等
    assert hk_side_cost(500_000, "buy", HKFees()) == hk_side_cost(500_000, "sell", HKFees())


def test_hk_佣金最低3港元():
    # 名义 1000 港元时佣金按比例只有 0.3，须抬到 3.0
    c = hk_side_cost(1_000, "buy", HKFees(platform_fee=0.0))
    比例项 = 1_000 * (0.000042 + 0.0000565 + 0.000027 + 0.0000015)
    assert c == pytest.approx(3.0 + 比例项)


def test_hk_交易费与证监会征费的最低001():
    # 名义 100 港元：交易费 0.00565 < 0.01，证监会 0.0027 < 0.01，都要抬到 0.01
    c = hk_side_cost(100, "buy", HKFees(platform_fee=0.0))
    assert c == pytest.approx(3.0 + 100 * 0.000042 + 0.01 + 0.01 + 100 * 0.0000015)


def test_单腿往返50万_约14bps():
    bps = single_leg_roundtrip_bps(500_000, bid=38.44, ask=38.46, fees=HKFees())
    assert bps == pytest.approx(14.34, abs=0.05)


def test_单腿往返随名义摊薄平台费():
    小 = single_leg_roundtrip_bps(100_000, 38.44, 38.46)
    大 = single_leg_roundtrip_bps(5_000_000, 38.44, 38.46)
    assert 小 > 大
    assert 小 == pytest.approx(16.74, abs=0.05)


def test_maker口径不付价差():
    taker = single_leg_roundtrip_bps(500_000, 38.44, 38.46, taker=True)
    maker = single_leg_roundtrip_bps(500_000, 38.44, 38.46, taker=False)
    assert taker - maker == pytest.approx(spread_cost_bps(38.44, 38.46), abs=1e-9)


def test_spread_cost_bps用中价做分母():
    assert spread_cost_bps(38.44, 38.46) == pytest.approx(0.02 / 38.45 * 1e4)


def test_kr_卖出比买入贵一个证券交易税():
    买 = kr_side_cost(100_000_000, "buy", KRFees())
    卖 = kr_side_cost(100_000_000, "sell", KRFees())
    assert 卖 - 买 == pytest.approx(100_000_000 * 0.002)


def test_kr_往返比例费36bps():
    n = 100_000_000
    往返 = kr_side_cost(n, "buy", KRFees(platform_fee=0.0)) + kr_side_cost(n, "sell", KRFees(platform_fee=0.0))
    assert 往返 / n * 1e4 == pytest.approx(36.0)


def test_阶梯平台费按月累计单数递减():
    assert tiered_platform_fee(1) == 30
    assert tiered_platform_fee(5) == 30
    assert tiered_platform_fee(6) == 15
    assert tiered_platform_fee(20) == 15
    assert tiered_platform_fee(21) == 10
    assert tiered_platform_fee(100) == 9
    assert tiered_platform_fee(101) == 8
    assert tiered_platform_fee(6001) == 1
    assert tiered_platform_fee(999_999) == 1


def test_双腿约99bps_杠杆放大韩国腿():
    # 对冲 1 元 7709 需要 2 元正股名义，韩国 0.2% 卖出税被放大成 40bps
    bps = two_leg_roundtrip_bps(
        notional_hkd=1_000_000, hk_bid=38.44, hk_ask=38.46,
        kr_bid=1_702_000, kr_ask=1_703_000, krw_per_hkd=176.8,
    )
    assert bps == pytest.approx(98, abs=3)


def test_双腿远贵于单腿():
    单 = single_leg_roundtrip_bps(1_000_000, 38.44, 38.46)
    双 = two_leg_roundtrip_bps(1_000_000, 38.44, 38.46, 1_702_000, 1_703_000, 176.8)
    assert 双 > 单 * 5
```

- [ ] **Step 3: 跑测试确认全红**

Run: `cd ~/Documents/Claude/Projects/hynix-basis-monitor && python3 -m pytest tests/test_costs.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'collector.costs'`

- [ ] **Step 4: 写实现**

`collector/costs.py`：

```python
"""富途实际费率模型。纯函数，无 IO。

费率抓自富途证券（香港）帮助中心 2026-08-26：
  港股 https://www.futuhk.com/hans/support/topic2_335
  韩股 https://www.futuhk.com/hans/support/topic2_2402

铁律：这些是**输入参数不是测量值**。费率会调整，阶梯档位取决于当月单数，
实际以券商账单为准。所有默认值集中在此处，不散落到别的模块。
"""
from __future__ import annotations

from dataclasses import dataclass

LEVERAGE_DEFAULT = 2.0


@dataclass(frozen=True)
class HKFees:
    """港股（7709.HK 为 ETP，免印花税）。"""
    commission_rate: float = 0.0003        # 0.03%
    commission_min: float = 3.0            # HKD/笔
    platform_fee: float = 15.0             # HKD/笔，固定式套餐
    settlement_rate: float = 0.000042      # 0.0042%  香港结算所
    trading_fee_rate: float = 0.0000565    # 0.00565% HKEX
    trading_fee_min: float = 0.01
    sfc_levy_rate: float = 0.000027        # 0.0027%  证监会
    sfc_levy_min: float = 0.01
    afrc_levy_rate: float = 0.0000015      # 0.00015% 财汇局
    stamp_duty_rate: float = 0.0           # ETP 豁免；普通股为 0.001
    # 交易系统使用费 0.50 HKD/次成交 已于 2023-01-01 取消，故不建模


@dataclass(frozen=True)
class KRFees:
    """韩股。证券交易税只在卖出时收，是双腿口径成本的主要来源。"""
    commission_rate: float = 0.0008        # 0.08%
    commission_min: float = 2000.0         # KRW/笔
    platform_fee: float = 3000.0           # KRW/笔
    sell_tax_rate: float = 0.002           # 0.2% KOSPI/KOSDAQ，仅卖出


# 阶梯式平台使用费：(每月累计单数上界, 每笔港元)，上界为 None 表示无上限
_TIERS: list[tuple[int | None, float]] = [
    (5, 30), (20, 15), (50, 10), (100, 9), (500, 8), (1000, 7),
    (2000, 6), (3000, 5), (4000, 4), (5000, 3), (6000, 2), (None, 1),
]


def tiered_platform_fee(monthly_order_index: int) -> float:
    """阶梯式套餐下第 N 笔订单的平台使用费（N 从 1 起）。"""
    for upper, fee in _TIERS:
        if upper is None or monthly_order_index <= upper:
            return fee
    return _TIERS[-1][1]


def hk_side_cost(notional_hkd: float, side: str, fees: HKFees = HKFees(),
                 platform_fee: float | None = None) -> float:
    """港股单边成本（HKD）。

    注意各项的最低收费各自独立生效，不能先加总再取最低。
    """
    pf = fees.platform_fee if platform_fee is None else platform_fee
    total = max(notional_hkd * fees.commission_rate, fees.commission_min)
    total += notional_hkd * fees.settlement_rate
    total += max(notional_hkd * fees.trading_fee_rate, fees.trading_fee_min)
    total += max(notional_hkd * fees.sfc_levy_rate, fees.sfc_levy_min)
    total += notional_hkd * fees.afrc_levy_rate
    if side == "sell" or fees.stamp_duty_rate:
        total += notional_hkd * fees.stamp_duty_rate
    return total + pf


def kr_side_cost(notional_krw: float, side: str, fees: KRFees = KRFees(),
                 platform_fee: float | None = None) -> float:
    """韩股单边成本（KRW）。证券交易税仅卖出侧。"""
    pf = fees.platform_fee if platform_fee is None else platform_fee
    total = max(notional_krw * fees.commission_rate, fees.commission_min)
    if side == "sell":
        total += notional_krw * fees.sell_tax_rate
    return total + pf


def spread_cost_bps(bid: float, ask: float) -> float:
    """两边都吃对价时，一次往返恰好付掉一个完整价差。"""
    mid = (bid + ask) / 2
    if mid <= 0:
        return 0.0
    return (ask - bid) / mid * 1e4


def single_leg_roundtrip_bps(notional_hkd: float, bid: float, ask: float,
                             fees: HKFees = HKFees(), platform_fee: float | None = None,
                             taker: bool = True) -> float:
    """只交易 7709、赌 basis 均值回复的往返成本（bps）。

    这是默认口径：双腿跨市场套利在富途费率下基本不可行（见 two_leg_roundtrip_bps）。
    """
    if notional_hkd <= 0:
        return float("inf")
    cash = (hk_side_cost(notional_hkd, "buy", fees, platform_fee)
            + hk_side_cost(notional_hkd, "sell", fees, platform_fee))
    bps = cash / notional_hkd * 1e4
    if taker:
        bps += spread_cost_bps(bid, ask)
    return bps


def two_leg_roundtrip_bps(notional_hkd: float, hk_bid: float, hk_ask: float,
                          kr_bid: float, kr_ask: float, krw_per_hkd: float,
                          hk_fees: HKFees = HKFees(), kr_fees: KRFees = KRFees(),
                          leverage: float = LEVERAGE_DEFAULT,
                          taker: bool = True) -> float:
    """跨市场双腿往返成本，以 7709 名义为分母（bps）。

    关键：7709 是 leverage 倍杠杆，持有 N 元 7709 等于 N*leverage 元正股敞口，
    所以对冲腿的名义是 N*leverage。韩国 0.2% 卖出税因此被放大 leverage 倍。
    """
    if notional_hkd <= 0:
        return float("inf")
    hk_bps = single_leg_roundtrip_bps(notional_hkd, hk_bid, hk_ask, hk_fees,
                                      taker=taker)
    hedge_hkd = notional_hkd * leverage
    hedge_krw = hedge_hkd * krw_per_hkd
    kr_cash = (kr_side_cost(hedge_krw, "buy", kr_fees)
               + kr_side_cost(hedge_krw, "sell", kr_fees))
    kr_bps_on_hedge = kr_cash / hedge_krw * 1e4
    if taker:
        kr_bps_on_hedge += spread_cost_bps(kr_bid, kr_ask)
    # 换算到以 7709 名义为分母
    return hk_bps + kr_bps_on_hedge * leverage
```

- [ ] **Step 5: 跑测试确认全绿**

Run: `python3 -m pytest tests/test_costs.py -q`
Expected: PASS，13 passed

- [ ] **Step 6: 提交**

```bash
git add requirements.txt collector/ tests/
git commit -m "feat(costs): 富途港股/韩股费率模型与往返成本计算"
```

---

### Task 2: SQLite 存储层

**Files:**
- Create: `collector/store.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: 无
- Produces:
  - `DB_PATH: str`（环境变量 `HYNIXMON_DB` 覆盖，默认 `<repo>/data/hynixmon.db`）
  - `connect(path: str = DB_PATH) -> sqlite3.Connection`
  - `init_db(conn) -> None`
  - `write_readings(conn, slot_ts: int, readings: list) -> None` — `readings` 元素需有 `.source/.value/.ccy/.source_ts/.meta/.error`
  - `write_book_tick(conn, ts: float, code: str, bid, ask, bid_vol, ask_vol, bid_orders, ask_orders) -> None`
  - `upsert_bars(conn, rows: list[dict]) -> int` — 幂等，返回新增行数；`rows` 键为 `ts/symbol/interval/o/h/l/c/v/origin`
  - `upsert_daily_ref(conn, rows: list[dict]) -> int` — 幂等；键为 `trade_date/symbol/ref_kind/value/ccy/origin`

- [ ] **Step 1: 写失败测试**

`tests/test_store.py`：

```python
import os
import sqlite3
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
```

- [ ] **Step 2: 跑测试确认全红**

Run: `python3 -m pytest tests/test_store.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'collector.store'`

- [ ] **Step 3: 写实现**

`collector/store.py`：

```python
"""SQLite 存储层。采集器与回补器共用。

schema 设计要点
  - 长表而非宽表：加一个数据源不改 schema，缺一个源不产生空列
  - slot_ts（对齐格）与 ts（实际采集时刻）分开存，才能事后审计对齐误差
  - age_sec 是关键字段：本项目两条腿来自两个互不相干的时间戳域，
    不带新鲜度标注的 basis 数字无法解释
  - bars 与 snapshots 分表：回补数据的分辨率、时间戳语义、价格类型
    （成交 OHLC vs 盘口中价）三者都与自采不同，混表就是给自己挖坑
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
    before = conn.execute("SELECT count(*) FROM bars").fetchone()[0]
    conn.executemany(
        "INSERT OR IGNORE INTO bars(ts,symbol,interval,o,h,l,c,v,origin)"
        " VALUES(:ts,:symbol,:interval,:o,:h,:l,:c,:v,:origin)", rows)
    conn.commit()
    return conn.execute("SELECT count(*) FROM bars").fetchone()[0] - before


def upsert_daily_ref(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """日基准锚点。用 REPLACE：口径重算时要能覆盖旧值。"""
    before = conn.execute("SELECT count(*) FROM daily_ref").fetchone()[0]
    conn.executemany(
        "INSERT OR REPLACE INTO daily_ref(trade_date,symbol,ref_kind,value,ccy,origin)"
        " VALUES(:trade_date,:symbol,:ref_kind,:value,:ccy,:origin)", rows)
    conn.commit()
    return conn.execute("SELECT count(*) FROM daily_ref").fetchone()[0] - before
```

- [ ] **Step 4: 跑测试确认全绿**

Run: `python3 -m pytest tests/test_store.py -q`
Expected: PASS，8 passed

- [ ] **Step 5: 提交**

```bash
git add collector/store.py tests/test_store.py
git commit -m "feat(store): SQLite 长表 schema 与幂等回补写入"
```

---

### Task 3: 数据源适配层

**Files:**
- Create: `collector/sources.py`, `tests/fixtures/naver_000660.json`, `tests/fixtures/yahoo_usdkrw.json`, `tests/fixtures/yahoo_chart_7709.json`
- Test: `tests/test_sources.py`

**Interfaces:**
- Consumes: 无
- Produces:
  - `Reading` dataclass：`source, value, ccy, source_ts, meta, error`
  - 单位常量 `KRW_SHARE = "KRW_PER_SHARE"`、`HKD_SHARE = "HKD_PER_SHARE"`、`KRW_USD = "KRW_PER_USD"`、`HKD_USD = "HKD_PER_USD"`
  - `parse_naver(payload: dict) -> list[Reading]`
  - `parse_yahoo_quote(payload: dict, source: str, ccy: str) -> list[Reading]`
  - `parse_yahoo_bars(payload: dict, symbol: str, interval: str) -> list[dict]` — 返回 `store.upsert_bars` 可直接吃的 dict
  - `fetch_naver_hynix() -> list[Reading]`
  - `fetch_usdkrw() -> list[Reading]`
  - `fetch_usdhkd() -> list[Reading]`
  - `fetch_futu_7709(quote_ctx) -> list[Reading]`
  - `ALL_HTTP_FETCHERS: list`
  - `CODE_7709 = "HK.07709"`、`SYM_HYNIX = "000660.KS"`、`SYM_7709 = "7709.HK"`

  解析函数与抓取函数分离，是为了让解析逻辑离线可测——测试绝不联网。

- [ ] **Step 1: 抓真实响应存成 fixture**

```bash
cd ~/Documents/Claude/Projects/hynix-basis-monitor && mkdir -p tests/fixtures
curl -sL --max-time 20 --connect-timeout 8 -A "Mozilla/5.0" \
  -H "Referer: https://finance.naver.com/" \
  "https://polling.finance.naver.com/api/realtime/domestic/stock/000660" \
  -o tests/fixtures/naver_000660.json
curl -sL --max-time 20 --connect-timeout 8 -A "Mozilla/5.0" \
  "https://query1.finance.yahoo.com/v8/finance/chart/USDKRW=X?interval=1m&range=1d" \
  -o tests/fixtures/yahoo_usdkrw.json
curl -sL --max-time 20 --connect-timeout 8 -A "Mozilla/5.0" \
  "https://query1.finance.yahoo.com/v8/finance/chart/7709.HK?interval=1m&range=5d" \
  -o tests/fixtures/yahoo_chart_7709.json
ls -la tests/fixtures/
```

Expected: 三个文件都是非空 JSON（各几 KB 到几十 KB）

- [ ] **Step 2: 写失败测试**

`tests/test_sources.py`：

```python
"""解析层测试。全部走离线 fixture，绝不联网。"""
import json
import os

import pytest

from collector import sources as S

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def load(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


def test_parse_naver_取到现价与昨收():
    rs = S.parse_naver(load("naver_000660.json"))
    by = {r.source: r for r in rs}
    assert "naver_hynix_last" in by and "naver_hynix_prev_close" in by
    last, prev = by["naver_hynix_last"], by["naver_hynix_prev_close"]
    assert last.value > 100_000            # SK 海力士是百万韩元级
    assert last.ccy == S.KRW_SHARE
    assert prev.value > 100_000
    assert last.error is None


def test_parse_naver_千分位逗号必须剥掉():
    # "1,706,000" 直接 float() 会炸，这是最容易踩的坑
    rs = S.parse_naver(load("naver_000660.json"))
    last = next(r for r in rs if r.source == "naver_hynix_last")
    assert isinstance(last.value, float)


def test_parse_naver_带出市场状态与本地成交时间():
    rs = S.parse_naver(load("naver_000660.json"))
    last = next(r for r in rs if r.source == "naver_hynix_last")
    assert last.meta.get("market_status") in {"OPEN", "CLOSE", "PRE", "POST"}
    assert last.source_ts is not None      # 由 localTradedAt 解析而来
    assert last.source_ts > 1_700_000_000


def test_parse_naver_空数组报错而不是抛异常():
    rs = S.parse_naver({"datas": []})
    assert rs and rs[0].error


def test_parse_yahoo_quote():
    rs = S.parse_yahoo_quote(load("yahoo_usdkrw.json"), "fx_usdkrw", S.KRW_USD)
    assert len(rs) == 1
    assert 500 < rs[0].value < 5000        # USD/KRW 量级
    assert rs[0].ccy == S.KRW_USD
    assert rs[0].source_ts is not None


def test_parse_yahoo_bars_剔除空bar():
    rows = S.parse_yahoo_bars(load("yahoo_chart_7709.json"), "7709.HK", "1m")
    assert len(rows) > 100
    assert all(r["c"] is not None for r in rows)
    assert all(r["origin"] == "yahoo" for r in rows)
    assert all(r["symbol"] == "7709.HK" and r["interval"] == "1m" for r in rows)
    ts = [r["ts"] for r in rows]
    assert ts == sorted(ts)


def test_parse_yahoo_bars_键与store对齐():
    rows = S.parse_yahoo_bars(load("yahoo_chart_7709.json"), "7709.HK", "1m")
    assert set(rows[0]) == {"ts", "symbol", "interval", "o", "h", "l", "c", "v", "origin"}


def test_reading_默认值():
    r = S.Reading(source="x")
    assert r.value is None and r.meta == {} and r.error is None
```

- [ ] **Step 3: 跑测试确认全红**

Run: `python3 -m pytest tests/test_sources.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'collector.sources'`

- [ ] **Step 4: 写实现**

`collector/sources.py`：

```python
"""数据源适配层。

铁律：本层只取原始值，不做任何单位换算。
raw value / ccy / source_ts 原样入库，口径换算全部留给分析层——
日基准、汇率源、杠杆倍数这些参数一定会被反复调整，
调一次就要重采数据的设计不可接受。

解析（parse_*）与抓取（fetch_*）分离，让解析逻辑离线可测。
所有网络调用强制超时（见 ~/.claude/CLAUDE.md 全局约定）。

已验证的负面结论：富途 OpenAPI 不提供韩股行情（futu-api 10.10.7008 的
Market 枚举无 KR，get_global_state 无 market_kr），正股只能走 Naver。
"""
from __future__ import annotations

import datetime as dt
import json
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any

HTTP_TIMEOUT = 12
UA = "Mozilla/5.0 (X11; Linux x86_64)"

CODE_7709 = "HK.07709"      # 富途代码
SYM_7709 = "7709.HK"        # Yahoo 代码
SYM_HYNIX = "000660.KS"     # Yahoo 代码
NAVER_HYNIX = "000660"      # Naver 代码

# 单位标签
KRW_SHARE = "KRW_PER_SHARE"
HKD_SHARE = "HKD_PER_SHARE"
KRW_USD = "KRW_PER_USD"
HKD_USD = "HKD_PER_USD"


@dataclass
class Reading:
    source: str
    value: float | None = None
    ccy: str | None = None
    source_ts: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


def _get_json(url: str, headers: dict | None = None, timeout: int = HTTP_TIMEOUT) -> Any:
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _err(source: str, e: Exception) -> Reading:
    return Reading(source=source, error=f"{type(e).__name__}: {str(e)[:180]}")


def _num(x: Any) -> float:
    """Naver 的数字带千分位逗号，'1,706,000' 直接 float() 会炸。"""
    if isinstance(x, (int, float)):
        return float(x)
    return float(str(x).replace(",", "").strip())


# ---------------------------------------------------------------- Naver

def parse_naver(payload: dict) -> list[Reading]:
    """SK 海力士现价 + 昨收 + 市场状态。

    昨收单独作为一条 Reading，因为它是日收益率的分母，
    必须与现价同源同时刻取，不能事后从别处拼。
    """
    try:
        datas = payload.get("datas") or []
        if not datas:
            return [Reading(source="naver_hynix_last", error="empty_datas")]
        d = datas[0]
        last = _num(d["closePrice"])            # Naver 的 closePrice 即现价
        chg = _num(d["compareToPreviousClosePrice"])
        rising = str(d.get("compareToPreviousPrice", {}).get("code", "")) in {"2", "1"}
        prev = last - chg if rising else last + chg
        # code: 1=上涨停 2=上涨 3=持平 4=下跌停 5=下跌
        code = str(d.get("compareToPreviousPrice", {}).get("code", ""))
        prev = last - chg if code in {"1", "2"} else (last + chg if code in {"4", "5"} else last)

        src_ts = None
        if d.get("localTradedAt"):
            try:
                src_ts = dt.datetime.fromisoformat(d["localTradedAt"]).timestamp()
            except ValueError:
                src_ts = None

        ex = d.get("stockExchangeType") or {}
        meta = {
            "market_status": d.get("marketStatus"),
            "tradable": d.get("tradableStatus"),
            "delay_time": ex.get("delayTime"),
            "session": (d.get("overMarketPriceInfo") or {}).get("tradingSessionType"),
            "fluctuations_ratio": d.get("fluctuationsRatio"),
        }
        return [
            Reading(source="naver_hynix_last", value=last, ccy=KRW_SHARE,
                    source_ts=src_ts, meta=meta),
            Reading(source="naver_hynix_prev_close", value=prev, ccy=KRW_SHARE,
                    source_ts=src_ts, meta={"derived_from": "closePrice-compare"}),
        ]
    except Exception as e:
        return [_err("naver_hynix_last", e)]


def fetch_naver_hynix() -> list[Reading]:
    try:
        url = ("https://polling.finance.naver.com/api/realtime/domestic/stock/"
               + NAVER_HYNIX)
        return parse_naver(_get_json(url, {"Referer": "https://finance.naver.com/"}))
    except Exception as e:
        return [_err("naver_hynix_last", e)]


# ---------------------------------------------------------------- Yahoo

def parse_yahoo_quote(payload: dict, source: str, ccy: str) -> list[Reading]:
    try:
        m = payload["chart"]["result"][0]["meta"]
        return [Reading(source=source, value=float(m["regularMarketPrice"]), ccy=ccy,
                        source_ts=float(m["regularMarketTime"]),
                        meta={"prev_close": m.get("chartPreviousClose")})]
    except Exception as e:
        return [_err(source, e)]


def parse_yahoo_bars(payload: dict, symbol: str, interval: str) -> list[dict]:
    """Yahoo chart → store.upsert_bars 可直接吃的 dict 列表。

    Yahoo 会给出 close 全为 null 的空 bar（休市分钟），必须剔除，
    否则前向填充会把休市当成"价格不变"。
    """
    r = payload["chart"]["result"][0]
    ts = r["timestamp"]
    q = r["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(ts):
        c = q["close"][i]
        if c is None:
            continue
        out.append({"ts": int(t), "symbol": symbol, "interval": interval,
                    "o": q["open"][i], "h": q["high"][i], "l": q["low"][i],
                    "c": c, "v": q["volume"][i], "origin": "yahoo"})
    out.sort(key=lambda x: x["ts"])
    return out


def fetch_yahoo_chart(symbol: str, interval: str, rng: str) -> dict:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?interval={interval}&range={rng}")
    return _get_json(url)


def fetch_usdkrw() -> list[Reading]:
    """USD/KRW。Yahoo 1m 线密（实测 380/381 有值），失败回退 Naver 韩亚银行牌价。"""
    try:
        return parse_yahoo_quote(fetch_yahoo_chart("USDKRW=X", "1m", "1d"),
                                 "fx_usdkrw", KRW_USD)
    except Exception:
        pass
    try:
        d = _get_json("https://api.stock.naver.com/marketindex/exchange/FX_USDKRW")
        return [Reading(source="fx_usdkrw", value=_num(d["closePrice"]), ccy=KRW_USD,
                        source_ts=None, meta={"fallback": "naver_hana"})]
    except Exception as e:
        return [_err("fx_usdkrw", e)]


def fetch_usdhkd() -> list[Reading]:
    """USD/HKD。联系汇率制，日频源足够；meta.date 记录报价日期用于判断新鲜度。"""
    try:
        d = _get_json("https://api.frankfurter.app/latest?from=USD&to=HKD")
        return [Reading(source="fx_usdhkd", value=float(d["rates"]["HKD"]),
                        ccy=HKD_USD, source_ts=None,
                        meta={"date": d.get("date"), "frequency": "daily"})]
    except Exception as e:
        return [_err("fx_usdhkd", e)]


# ----------------------------------------------------------------- 富途

def fetch_futu_7709(quote_ctx) -> list[Reading]:
    """7709.HK 盘口 bid/ask 与昨收。

    与 3030 不同，7709 盘口极厚（日成交 HK$36.8 亿、买卖各万股级），
    但仍取盘口中价而非成交价，因为中价是无成交时刻唯一有定义的价格。
    昨收从快照取，是口径 O 的分母。
    """
    from futu import RET_OK
    out: list[Reading] = []
    try:
        r, ob = quote_ctx.get_order_book(CODE_7709, num=5)
        if r != RET_OK:
            return [_err("futu_7709_bid", RuntimeError(str(ob)[:150]))]
        bids, asks = ob.get("Bid") or [], ob.get("Ask") or []
        if not bids or not asks:
            return [Reading(source="futu_7709_bid", error="empty_book"),
                    Reading(source="futu_7709_ask", error="empty_book")]
        svr_ts = ob.get("svr_recv_time_bid") or ob.get("svr_recv_time_ask")
        for name, lvl, side in (("bid", bids[0], bids), ("ask", asks[0], asks)):
            out.append(Reading(
                source=f"futu_7709_{name}", value=float(lvl[0]), ccy=HKD_SHARE,
                source_ts=None,
                meta={"volume": float(lvl[1]), "order_count": int(lvl[2]),
                      "depth5": [[float(x[0]), float(x[1])] for x in side[:5]],
                      "svr_recv_time": str(svr_ts) if svr_ts else None},
            ))
    except Exception as e:
        return [_err("futu_7709_bid", e)]

    try:
        r, snap = quote_ctx.get_market_snapshot([CODE_7709])
        if r == RET_OK and len(snap):
            row = snap.iloc[0]
            out.append(Reading(source="futu_7709_prev_close",
                               value=float(row["prev_close_price"]), ccy=HKD_SHARE,
                               meta={"update_time": str(row.get("update_time"))}))
    except Exception as e:
        out.append(_err("futu_7709_prev_close", e))
    return out


def fetch_market_state(quote_ctx) -> Reading:
    try:
        from futu import RET_OK
        ret, st = quote_ctx.get_global_state()
        if ret != RET_OK:
            return Reading(source="futu_market_state", error=str(st)[:150])
        return Reading(source="futu_market_state", value=None, ccy="STATE",
                       meta={"market_hk": str(st.get("market_hk"))})
    except Exception as e:
        return Reading(source="futu_market_state", error=f"{type(e).__name__}: {e}")


ALL_HTTP_FETCHERS = [fetch_naver_hynix, fetch_usdkrw, fetch_usdhkd]
```

- [ ] **Step 5: 跑测试确认全绿**

Run: `python3 -m pytest tests/test_sources.py -q`
Expected: PASS，8 passed

- [ ] **Step 6: 提交**

```bash
git add collector/sources.py tests/test_sources.py tests/fixtures/
git commit -m "feat(sources): Naver/Yahoo/富途 数据源适配层与离线解析测试"
```

---

### Task 4: 采集主循环

**Files:**
- Create: `collector/collect.py`
- Test: `tests/test_collect.py`

**Interfaces:**
- Consumes: `store.*`、`sources.*`
- Produces:
  - `SLOT_SEC = 10`、`ROUND_BUDGET = 8`
  - `TIERS: list[tuple[callable, int]]`
  - `due_fetchers(rnd: int, korea_open: bool) -> list` — 按轮次与韩国开市状态挑本轮要采的源
  - `collect_round(conn, futu_ctx, korea_open: bool) -> tuple[int, list[Reading]]`
  - `BookRecorder`、`make_futu_ctx(recorder)`、`main()`

- [ ] **Step 1: 写失败测试**

`tests/test_collect.py`：

```python
from collector import collect, sources as S


def test_slot为10秒():
    assert collect.SLOT_SEC == 10


def test_韩国开市时naver每轮都采():
    for rnd in range(6):
        assert S.fetch_naver_hynix in collect.due_fetchers(rnd, korea_open=True)


def test_韩国休市时naver降到60秒():
    hit = [r for r in range(12) if S.fetch_naver_hynix in collect.due_fetchers(r, korea_open=False)]
    assert hit == [0, 6]        # every 6 轮 = 60 秒


def test_汇率60秒一次():
    hit = [r for r in range(12) if S.fetch_usdkrw in collect.due_fetchers(r, korea_open=True)]
    assert hit == [0, 6]


def test_usdhkd_15分钟一次():
    hit = [r for r in range(200) if S.fetch_usdhkd in collect.due_fetchers(r, korea_open=True)]
    assert hit == [0, 90]       # every 90 轮 = 900 秒


def test_轮次由slot推导而非内部计数器():
    # 服务重启后节奏不能乱，同一个 rnd 必须给出同一组源
    assert collect.due_fetchers(7, True) == collect.due_fetchers(7, True)
```

- [ ] **Step 2: 跑测试确认全红**

Run: `python3 -m pytest tests/test_collect.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'collector.collect'`

- [ ] **Step 3: 写实现**

`collector/collect.py`：

```python
"""采集器：10 秒对齐快照 + 7709 盘口变动旁录。

采样周期定 10 秒的依据不是限频，是信息增益与源的礼貌边界：
  - Naver 自家前端 pollingInterval=7000，取 10s 比它慢，不至于被封。
    数据源被封是本项目最大的单点风险，宁可慢
  - 7709 tick 5.2bps、正股 tick 5.9bps，而 basis 的 σ 预期在几十 bps 量级
  - 有信息量的事件（韩国开盘跳空、14:30 交接、HK 开盘补涨）都是分钟级

韩国休市时把 Naver 降到 60s：价格已冻结，采更密没有信息增益，
但仍要采，因为盘后（시간외）会有成交。
"""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import sources as S
from collector import store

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
    """本轮该采哪些源。轮次由 slot_ts 推导而非内部计数器，
    服务重启后节奏不乱，慢变量始终落在整边界上。"""
    out = []
    for fn, every_open, every_closed in TIERS:
        every = every_open if korea_open else every_closed
        if rnd % every == 0:
            out.append(fn)
    return out


def korea_is_open(now: float | None = None) -> bool:
    """KRX 09:00-15:30 KST，工作日，无午休。

    仅用于决定采样频率，不用于数据取舍——真实市场状态以 Naver
    响应里的 marketStatus 为准（节假日本函数判断不了）。
    """
    t = time.gmtime((now or time.time()) + 9 * 3600)      # UTC+9
    if t.tm_wday >= 5:
        return False
    mins = t.tm_hour * 60 + t.tm_min
    return 9 * 60 <= mins < 15 * 60 + 30


class BookRecorder:
    """富途 push 回调：盘口每次真实变动就记一笔。

    7709 盘口很活，旁录量会远大于 3030。价值在于给每个 10 秒格
    标上盘口新鲜度，并支撑"这个偏离能做多少钱"的深度分析。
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

    连的是 goldmon-opend.service 那一个实例——不新起，避免抢行情权限。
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
        ret, msg = ctx.subscribe([S.CODE_7709], [SubType.ORDER_BOOK], subscribe_push=True)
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
    g = lambda s: next((r.value for r in ok if r.source == s), None)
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
```

- [ ] **Step 4: 跑测试确认全绿**

Run: `python3 -m pytest tests/test_collect.py -q`
Expected: PASS，6 passed

- [ ] **Step 5: 冒烟——本地跑 3 轮看是否落库**

```bash
HYNIXMON_DB=/tmp/smoke.db timeout 35 python3 collector/collect.py; \
sqlite3 /tmp/smoke.db "SELECT source, count(*), sum(error IS NOT NULL) FROM snapshots GROUP BY source;"
```

Expected: `naver_hynix_last` 有 3 行左右且失败数为 0；`futu_7709_*` 因本机无 OpenD 记 `no_futu_connection`，属预期（Mac 上没跑 OpenD）。
注：macOS 无 `timeout`，用 `python3 -c "import subprocess,sys;p=subprocess.Popen(sys.argv[1:]);import time;time.sleep(35);p.terminate()" python3 collector/collect.py` 或直接 Ctrl-C。

- [ ] **Step 6: 提交**

```bash
git add collector/collect.py tests/test_collect.py
git commit -m "feat(collect): 10 秒分层采样主循环与盘口 push 旁录"
```

---

### Task 5: Yahoo 历史回补

**Files:**
- Create: `collector/backfill.py`
- Test: `tests/test_backfill.py`

**Interfaces:**
- Consumes: `store.*`、`sources.parse_yahoo_bars`、`sources.fetch_yahoo_chart`
- Produces:
  - `KRX_CLOSE_HKT = (14, 30)`
  - `hk_price_at_krx_close(bars_1m: list[dict], trade_date: str) -> float | None` — 从 7709 的 1m bar 里取当日 14:30 HKT 那根的收盘；找不到则取 14:30 之前最近的一根
  - `build_daily_refs(bars_7709_1m, bars_7709_1d, bars_hynix_1d) -> list[dict]`
  - `run(conn, full: bool = False) -> str`
  - `main()` — 支持 `--full`

- [ ] **Step 1: 写失败测试**

`tests/test_backfill.py`：

```python
import datetime as dt
import os
import tempfile

import pytest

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
    bars = [{"ts": hkt_ts("2026-08-25", 15, 0), "c": 99.0}]
    assert backfill.hk_price_at_krx_close(bars, "2026-08-25") is None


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


def test_回补幂等():
    d = tempfile.mkdtemp()
    conn = store.connect(os.path.join(d, "t.db"))
    store.init_db(conn)
    rows = [{"ts": 100, "symbol": "7709.HK", "interval": "1d",
             "o": 1, "h": 2, "l": 1, "c": 1.5, "v": 5, "origin": "yahoo"}]
    store.upsert_bars(conn, rows)
    n = store.upsert_bars(conn, rows)
    assert n == 0
    conn.close()
```

- [ ] **Step 2: 跑测试确认全红**

Run: `python3 -m pytest tests/test_backfill.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'collector.backfill'`

- [ ] **Step 3: 写实现**

`collector/backfill.py`：

```python
"""Yahoo 历史回补。

回补的意义：7709 上市于 2025-10-16，日线可回溯到 2025-11-10（约 195 个交易日），
1m 线约 7 天。有了它，看板上线当天就有内容，不用等自采攒够样本。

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

from collector import sources as S
from collector import store

HKT = dt.timezone(dt.timedelta(hours=8))
KRX_CLOSE_HKT = (14, 30)      # KRX 15:30 KST = 14:30 HKT，产品 NAV 的真实重置点


def _hkt_date(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, HKT).strftime("%Y-%m-%d")


def hk_price_at_krx_close(bars_1m: list[dict], trade_date: str) -> float | None:
    """口径 K 的锚点：7709 在韩国收盘那一刻（14:30 HKT）的价。

    找不到正好 14:30 的 bar 就取之前最近的一根——薄分钟缺 bar 很常见，
    不能因此丢掉整天的锚点。但绝不向后取，那会把韩国收盘后的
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
    (S.SYM_7709,  "1m", "5d"),
    (S.SYM_HYNIX, "1m", "5d"),
    ("USDKRW=X",  "1m", "5d"),
    (S.SYM_7709,  "1d", "1mo"),
    (S.SYM_HYNIX, "1d", "1mo"),
    ("USDKRW=X",  "1d", "1mo"),
]
_JOBS_FULL = [
    (S.SYM_7709,  "1m", "7d"),
    (S.SYM_HYNIX, "1m", "7d"),
    ("USDKRW=X",  "1m", "7d"),
    (S.SYM_7709,  "1d", "2y"),
    (S.SYM_HYNIX, "1d", "2y"),
    ("USDKRW=X",  "1d", "2y"),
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
```

- [ ] **Step 4: 跑测试确认全绿**

Run: `python3 -m pytest tests/test_backfill.py -q`
Expected: PASS，6 passed

- [ ] **Step 5: 真跑一次全量回补并核对**

```bash
HYNIXMON_DB=/tmp/bf.db python3 collector/backfill.py --full
sqlite3 /tmp/bf.db "SELECT symbol, interval, count(*), date(min(ts),'unixepoch'), date(max(ts),'unixepoch') FROM bars GROUP BY symbol, interval;"
sqlite3 /tmp/bf.db "SELECT ref_kind, count(*) FROM daily_ref GROUP BY ref_kind;"
HYNIXMON_DB=/tmp/bf.db python3 collector/backfill.py --full   # 第二次应 bars+0
```

Expected: `7709.HK/1d` 约 195 行且起始日期约 2025-11-10；三种 `ref_kind` 都有行；第二次跑输出 `bars+0`

- [ ] **Step 6: 提交**

```bash
git add collector/backfill.py tests/test_backfill.py
git commit -m "feat(backfill): Yahoo 历史回补与日基准锚点固化"
```

---

### Task 6: 分析层（口径换算与统计）

**Files:**
- Create: `collector/analyze.py`
- Test: `tests/test_analyze.py`

**Interfaces:**
- Consumes: `store.DB_PATH`、`costs.*`
- Produces:
  - `LEVERAGE = 2.0`、`BASE_K = "K"`、`BASE_O = "O"`、`HKT`、`KST`
  - `basis_bps(r_prod: float, r_under: float, leverage: float = LEVERAGE) -> float`
  - `hkd_return(p, p_ref, fx, fx_ref) -> float`
  - `fx_identity_residual(basis_krw, basis_hkd, r_fx, r_krw) -> float` — 恒等式残差，应为 0
  - `load(db, since=None) -> tuple[DataFrame, DataFrame, DataFrame]` — `(snap, wide, ticks)`
  - `derive(w: DataFrame, refs: DataFrame) -> DataFrame` — 产出 `basis_K_krw / basis_K_hkd / basis_O_krw / basis_O_hkd / mid_7709 / spread_7709_bps / r_7709_K / r_hynix_krw_K / ...`
  - `regress_beta(w) -> dict` — `{"beta1", "beta2", "alpha", "r2", "n"}`
  - `depth_executable(depth5: list, notional_hkd: float) -> dict` — `{"filled_hkd", "vwap", "slippage_bps"}`
  - `report(db, since)` — 命令行报告

- [ ] **Step 1: 写失败测试**

`tests/test_analyze.py`：

```python
import numpy as np
import pytest

from collector import analyze as A


def test_basis_定义():
    # 产品涨 4%，正股涨 2%，2 倍杠杆完美跟踪 → basis = 0
    assert A.basis_bps(0.04, 0.02) == pytest.approx(0.0, abs=1e-9)


def test_basis_跟踪不足为负():
    assert A.basis_bps(0.039, 0.02) == pytest.approx(-10.0, abs=1e-6)


def test_basis_杠杆倍数可配():
    assert A.basis_bps(0.03, 0.01, leverage=3.0) == pytest.approx(0.0, abs=1e-9)


def test_hkd_return():
    # 正股涨 2%，韩元对港币升 1% → HKD 口径涨 (1.02*1.01-1)
    r = A.hkd_return(p=102.0, p_ref=100.0, fx=1.01, fx_ref=1.0)
    assert r == pytest.approx(1.02 * 1.01 - 1)


def test_汇率恒等式精确成立():
    """basis_krw − basis_hkd = 2e4 · r_fx · (1 + r_krw)

    这是 spec 的核心恒等式。用精确形式而非一阶近似，
    因为 r_krw 大时一阶近似会有可观误差。
    """
    r_7709, r_krw, r_fx = 0.0371, 0.0180, 0.0035
    r_hkd = (1 + r_krw) * (1 + r_fx) - 1
    b_krw = A.basis_bps(r_7709, r_krw)
    b_hkd = A.basis_bps(r_7709, r_hkd)
    assert b_krw - b_hkd == pytest.approx(2e4 * r_fx * (1 + r_krw), abs=1e-6)
    assert A.fx_identity_residual(b_krw, b_hkd, r_fx, r_krw) == pytest.approx(0, abs=1e-6)


def test_汇率为零时两口径重合():
    b_krw = A.basis_bps(0.04, 0.02)
    b_hkd = A.basis_bps(0.04, A.hkd_return(102, 100, 1.0, 1.0))
    assert b_krw == pytest.approx(b_hkd, abs=1e-9)


def test_regress_beta_完美2倍杠杆无汇率敞口():
    import pandas as pd
    rng = np.random.default_rng(0)
    r_krw = rng.normal(0, 0.01, 400)
    r_fx = rng.normal(0, 0.003, 400)
    w = pd.DataFrame({"r_7709_K": 2 * r_krw, "r_hynix_krw_K": r_krw, "r_fx": r_fx})
    out = A.regress_beta(w)
    assert out["beta1"] == pytest.approx(2.0, abs=0.02)
    assert out["beta2"] == pytest.approx(0.0, abs=0.05)
    assert out["r2"] > 0.99


def test_regress_beta_裸汇率敞口():
    import pandas as pd
    rng = np.random.default_rng(1)
    r_krw = rng.normal(0, 0.01, 400)
    r_fx = rng.normal(0, 0.003, 400)
    w = pd.DataFrame({"r_7709_K": 2 * r_krw + 2 * r_fx,
                      "r_hynix_krw_K": r_krw, "r_fx": r_fx})
    out = A.regress_beta(w)
    assert out["beta2"] == pytest.approx(2.0, abs=0.05)


def test_depth_executable_单档吃满():
    d = A.depth_executable([[38.46, 14400], [38.48, 20000]], notional_hkd=100_000)
    # 100000/38.46 ≈ 2600 股 < 14400，一档吃满，无滑点
    assert d["vwap"] == pytest.approx(38.46)
    assert d["slippage_bps"] == pytest.approx(0.0, abs=1e-9)
    assert d["filled_hkd"] == pytest.approx(100_000, rel=1e-3)


def test_depth_executable_吃穿多档有滑点():
    d = A.depth_executable([[38.46, 1000], [38.48, 1000], [38.50, 100000]],
                           notional_hkd=1_000_000)
    assert d["vwap"] > 38.46
    assert d["slippage_bps"] > 0


def test_depth_executable_深度不足只填部分():
    d = A.depth_executable([[38.46, 100]], notional_hkd=1_000_000)
    assert d["filled_hkd"] < 1_000_000
    assert d["filled_hkd"] == pytest.approx(38.46 * 100)
```

- [ ] **Step 2: 跑测试确认全红**

Run: `python3 -m pytest tests/test_analyze.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'collector.analyze'`

- [ ] **Step 3: 写实现**

`collector/analyze.py`。核心纯函数如下，`load` / `derive` / `report` 按 `gold-basis-monitor/collector/analyze.py` 的同名函数改写（pivot 成宽表、慢变量 ffill、按 HKT 分时段统计）：

```python
"""分析器：只读库，可对任意区间重跑。

口径（见 spec）
  basis(t) = 1e4 · [ r_7709(t) − LEVERAGE · r_hynix(t) ]

  日基准 K（默认）：两条腿都从"韩国昨日收盘那一刻"起算，
                    7709 用 daily_ref.hk_at_krx_close，是产品 NAV 的真实重置点
  日基准 O（对照）：各用各的官方昨收，贴近行情软件显示的涨跌幅

  汇率 KRW 口径：r_hynix 用 KRW 计价
  汇率 HKD 口径：r_hynix 折成 HKD

  恒等式 basis_krw − basis_hkd = 2e4 · r_fx · (1 + r_krw)，
  由 fx_identity_residual 断言，是分析层最重要的自检。
"""
from __future__ import annotations

import argparse
import os
import sqlite3

import numpy as np
import pandas as pd

from collector import costs, store

LEVERAGE = 2.0
HKT = "Asia/Hong_Kong"
KST = "Asia/Seoul"
BASE_K, BASE_O = "K", "O"
DB_PATH = store.DB_PATH


def basis_bps(r_prod: float, r_under: float, leverage: float = LEVERAGE) -> float:
    """产品日内收益减去 leverage 倍正股日内收益，单位 bps。

    价格水平不可比——7709 只承诺跟踪单日收益的 2 倍，
    多日持有会有路径依赖的杠杆衰减。所以只能比收益率。
    """
    return 1e4 * (r_prod - leverage * r_under)


def hkd_return(p: float, p_ref: float, fx: float, fx_ref: float) -> float:
    """正股折成 HKD 后的日内收益。fx 为 KRW→HKD（或任何一致的方向）。"""
    return (p * fx) / (p_ref * fx_ref) - 1


def fx_identity_residual(basis_krw: float, basis_hkd: float,
                         r_fx: float, r_krw: float,
                         leverage: float = LEVERAGE) -> float:
    """恒等式残差，理论上恒为 0。任何非零都说明口径实现有 bug。"""
    return (basis_krw - basis_hkd) - leverage * 1e4 * r_fx * (1 + r_krw)


def regress_beta(w: pd.DataFrame) -> dict:
    """r_7709 = α + β₁·r_krw + β₂·r_fx  最小二乘。

    β₁ 应 ≈ LEVERAGE，偏离量即杠杆跟踪误差。
    β₂ ≈ 0 说明产品对冲了汇率；≈1 或 2 说明是裸汇率敞口。
    这条回归让"CSOP 招募书取不到"从阻塞项变成可测量的结论。
    """
    cols = ["r_7709_K", "r_hynix_krw_K", "r_fx"]
    d = w[cols].replace([np.inf, -np.inf], np.nan).dropna()
    if len(d) < 10:
        return {"beta1": None, "beta2": None, "alpha": None, "r2": None, "n": len(d)}
    X = np.column_stack([np.ones(len(d)), d["r_hynix_krw_K"], d["r_fx"]])
    y = d["r_7709_K"].to_numpy()
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    ss_tot = float(((y - y.mean()) ** 2).sum())
    r2 = 1 - float((resid ** 2).sum()) / ss_tot if ss_tot > 0 else None
    return {"alpha": float(coef[0]), "beta1": float(coef[1]),
            "beta2": float(coef[2]), "r2": r2, "n": int(len(d))}


def depth_executable(depth5, notional_hkd: float) -> dict:
    """按五档吃单，回答"这个偏离能做多少钱"。

    depth5 形如 [[price, volume], ...]，已按价格优先排好。
    深度不足时只填部分，filled_hkd < notional_hkd —— 这本身就是结论。
    """
    if not depth5 or notional_hkd <= 0:
        return {"filled_hkd": 0.0, "vwap": None, "slippage_bps": None}
    top = float(depth5[0][0])
    need, cost, shares = notional_hkd, 0.0, 0.0
    for px, vol in depth5:
        px, vol = float(px), float(vol)
        take = min(vol, need / px) if px > 0 else 0.0
        if take <= 0:
            break
        shares += take
        cost += take * px
        need -= take * px
        if need <= 1e-9:
            break
    if shares <= 0:
        return {"filled_hkd": 0.0, "vwap": None, "slippage_bps": None}
    vwap = cost / shares
    return {"filled_hkd": cost, "vwap": vwap,
            "slippage_bps": abs(vwap - top) / top * 1e4}
```

`load` / `derive` / `report` 的实现要点（照 `gold-basis-monitor` 的对应函数改写）：

- `load(db, since)`：从 `snapshots` 取 `error IS NULL AND value IS NOT NULL` 的行，`pivot_table(index="slot_ts", columns="source", values="value")` 成宽表，另外 pivot 一份 `age_sec` 加后缀 `__age`；索引转 `DatetimeIndex` 并 `tz_convert(HKT)`；同时读 `book_ticks` 与 `daily_ref`。
- `derive(w, refs)`：
  1. 慢变量 `fx_usdkrw` / `fx_usdhkd` / `naver_hynix_prev_close` 做 `ffill`（日频与准日频源，这是正确语义不是掩盖缺失）
  2. `mid_7709 = (futu_7709_bid + futu_7709_ask) / 2`；`spread_7709_bps = (ask-bid)/mid*1e4`
  3. `fx_krwhkd = fx_usdhkd / fx_usdkrw`（KRW→HKD）
  4. 按 HKT 日期 join `daily_ref`，取出 `hk_at_krx_close` / `hkex_close` / `krx_close` 三个锚点。**注意 daily_ref 存的是当日锚点，做分母时要取"上一个交易日"的值**，用 `shift(1)` 在按日去重后的序列上取，不能直接用当日。
  5. 分别算 `r_7709_K / r_7709_O / r_hynix_krw_K / r_hynix_krw_O`，以及 HKD 口径的 `r_hynix_hkd_K / r_hynix_hkd_O`
  6. 四条 basis：`basis_K_krw / basis_K_hkd / basis_O_krw / basis_O_hkd`
  7. `r_fx = fx_krwhkd / fx_krwhkd_ref - 1`
  8. 计算 `fx_identity_residual` 存为列 `fx_resid`，在 `report` 里打印其 `abs().max()`，非零即报警
  9. `regime` 列：按 HKT 分钟数打标 `pre_hk`(08:00-09:30) / `both`(09:30-12:00,13:00-14:30) / `hk_lunch`(12:00-13:00) / `hk_solo`(14:30-16:00) / `closed`
- `report(db, since)`：打印采集健康度、四条 basis 的 `n/mean/σ/p5/p50/p95/|max|`、按 `regime` 分组的 basis 统计、按正股 `age_sec` 分层（`<15s` vs `>60s`）的 basis 统计、`regress_beta` 结果、盘口 spread 统计、以及**穿出单腿成本带的频次**（用 `costs.single_leg_roundtrip_bps` 按默认 50 万名义算带宽）。

- [ ] **Step 4: 跑测试确认全绿**

Run: `python3 -m pytest tests/test_analyze.py -q`
Expected: PASS，11 passed

- [ ] **Step 5: 对回补库跑一次报告**

```bash
HYNIXMON_DB=/tmp/bf.db python3 collector/backfill.py --full >/dev/null
HYNIXMON_DB=/tmp/bf.db python3 collector/analyze.py --since 2026-08-01
```

Expected: 输出报告，`fx_resid` 的 `|max|` 应 < 1e-6

- [ ] **Step 6: 提交**

```bash
git add collector/analyze.py tests/test_analyze.py
git commit -m "feat(analyze): 双日基准×双汇率口径换算、β 回归与盘口可执行量"
```

---

### Task 7: 看板数据导出

**Files:**
- Create: `collector/export_web.py`
- Test: `tests/test_export_web.py`

**Interfaces:**
- Consumes: `analyze.*`
- Produces:
  - `OUT_DIR`（环境变量 `HYNIXMON_WEB`，默认 `<repo>/web`）
  - `RECENT_H = 8`、`LONG_D = 14`、`LONG_RULE = "1min"`
  - `clean(seq, nd=3) -> list`
  - `build(w, ticks, refs, full: bool) -> dict`
  - `write(obj, name) -> int`（写 `.tmp` 后 `os.replace` 原子替换）
  - `run_recent() / run_long() / run_once() / main()`（支持 `--daemon --every=10`）

  输出 JSON 顶层键：`updated / n_slots / full_res / t / basis{K_krw,K_hkd,O_krw,O_hkd} / px{mid_7709,hynix,fx_krwhkd} / spread_7709 / hynix_age / regime / latest / stats / beta / costs / depth / origin_spans`

- [ ] **Step 1: 写失败测试**

`tests/test_export_web.py`：

```python
import json
import math
import os
import tempfile

import pandas as pd
import pytest

from collector import export_web as E


def test_clean_把NaN与Inf变成None():
    out = E.clean([1.234567, float("nan"), float("inf"), None, 2.0], nd=2)
    assert out == [1.23, None, None, None, 2.0]


def test_write原子替换且返回字节数(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "OUT_DIR", str(tmp_path))
    n = E.write({"a": 1}, "data.json")
    assert n > 0
    assert not os.path.exists(tmp_path / "data.json.tmp")   # tmp 必须已被 replace 掉
    assert json.loads((tmp_path / "data.json").read_text())["a"] == 1


def test_build输出四条basis与时间轴():
    idx = pd.date_range("2026-08-26 09:30", periods=5, freq="10s", tz="Asia/Hong_Kong")
    w = pd.DataFrame({
        "basis_K_krw": [1.0, 2.0, 3.0, 4.0, 5.0],
        "basis_K_hkd": [1.1, 2.1, 3.1, 4.1, 5.1],
        "basis_O_krw": [0.9, 1.9, 2.9, 3.9, 4.9],
        "basis_O_hkd": [1.2, 2.2, 3.2, 4.2, 5.2],
        "mid_7709": [38.45] * 5,
        "spread_7709_bps": [5.2] * 5,
        "regime": ["both"] * 5,
    }, index=idx)
    d = E.build(w, pd.DataFrame(), pd.DataFrame(), full=True)
    assert len(d["t"]) == 5
    assert set(d["basis"]) == {"K_krw", "K_hkd", "O_krw", "O_hkd"}
    assert d["basis"]["K_krw"] == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert d["full_res"] is True
    assert d["n_slots"] == 5


def test_build输出的json可序列化():
    idx = pd.date_range("2026-08-26 09:30", periods=3, freq="10s", tz="Asia/Hong_Kong")
    w = pd.DataFrame({"basis_K_krw": [1.0, float("nan"), 3.0],
                      "mid_7709": [38.4, 38.5, 38.6],
                      "regime": ["both"] * 3}, index=idx)
    d = E.build(w, pd.DataFrame(), pd.DataFrame(), full=True)
    s = json.dumps(d)          # NaN 若没清干净这里会产出非法 JSON
    assert "NaN" not in s and "Infinity" not in s
```

- [ ] **Step 2: 跑测试确认全红**

Run: `python3 -m pytest tests/test_export_web.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'collector.export_web'`

- [ ] **Step 3: 写实现**

按 `gold-basis-monitor/collector/export_web.py` 的结构改写。关键差异：

- 两个文件：`data.json`（最近 8 小时全分辨率 10s，高频刷新）与 `data_long.json`（最近 14 天降采样到 1min，低频刷新）。分开是因为全分辨率长周期 JSON 会到 MB 级。
- `clean()` 必须把 `NaN`/`Inf` 转成 `None`——`json.dumps` 默认会写出非法的 `NaN` 字面量，浏览器 `JSON.parse` 直接报错。
- `build()` 额外输出：
  - `beta`：`analyze.regress_beta(w)` 的结果，页面直接显示汇率对冲结论
  - `costs`：对若干档名义金额（10万/50万/100万/500万）预算好的单腿与双腿往返成本，页面切换名义时不用重算
  - `depth`：最新一档 `depth_executable` 在这几档名义下的滑点
  - `origin_spans`：`[{"from":ts,"to":ts,"origin":"yahoo"}]`，标注哪段是回补——**页面必须据此在图上画出区分**
  - `regime`：逐点的时段标签，页面用它给 `hk_solo`（14:30-16:00 裸奔段）加底纹
- `write()` 用 `.tmp` + `os.replace` 原子替换，页面不会读到半个文件。
- daemon 模式：`--every=10` 对应 `data.json`，`data_long.json` 每 300 秒一次。

- [ ] **Step 4: 跑测试确认全绿**

Run: `python3 -m pytest tests/test_export_web.py -q`
Expected: PASS，4 passed

- [ ] **Step 5: 真导出一次**

```bash
HYNIXMON_DB=/tmp/bf.db HYNIXMON_WEB=/tmp/web python3 collector/export_web.py
python3 -c "import json;d=json.load(open('/tmp/web/data_long.json'));print(sorted(d));print('pts',len(d['t']),'beta',d.get('beta'))"
```

Expected: 顶层键齐全，`json.load` 不报错（证明无 `NaN` 字面量）

- [ ] **Step 6: 提交**

```bash
git add collector/export_web.py tests/test_export_web.py
git commit -m "feat(export): 看板 JSON 导出，含 β 回归、成本档位与回补区间标注"
```

---

### Task 8: 看板页面（移动端优先）

**Files:**
- Create: `web/index.html`, `web/style.css`, `web/chart.js`, `web/app.js`

**Interfaces:**
- Consumes: `data.json` / `data_long.json`
- Produces: 静态页面，无构建步骤，无 CDN

**移动端硬要求**（`gold-basis-monitor/web/index.html:42` 的教训：`svg{width:100%;min-width:560px}` 配 `overflow-x:auto`，手机上图被撑到 560px 只能横向拖，且 hover tooltip 在触屏完全不触发）：

1. **SVG 绝不设 `min-width`。** `chart.js` 读容器 `getBoundingClientRect().width` 得到真实像素宽，以该宽度设 `viewBox` 与所有坐标，`ResizeObserver` 触发防抖重绘。这样任何屏宽下文字都是真实 px，不缩放不模糊。
2. **窄屏自适应降密度。** 容器宽 < 480px 时：X 轴刻度数从 6 降到 3，Y 轴刻度从 5 降到 4，左边距从 46px 降到 34px，图高从 220px 降到 170px，图例换行显示。
3. **交互用 Pointer Events**（`pointerdown`/`pointermove`/`pointerleave`），一套代码同时覆盖鼠标与触屏；触屏上 tooltip 跟手指走并在 `pointerup` 后延时 2.5 秒消失。给 SVG 加 `touch-action: pan-y`，保证纵向滑动仍能滚页面。
4. **表格不横向溢出。** 每个表包在 `.tablewrap{overflow-x:auto;-webkit-overflow-scrolling:touch}` 里；`@media (max-width:520px)` 下隐藏次要列（`.col-optional{display:none}`）。
5. **`body` 不得横向滚动。** `html,body{overflow-x:hidden;max-width:100%}`，且 `.wrap{padding:16px 12px}` 在窄屏收窄。
6. **控件可点。** 所有 `button` 最小点击区 `min-height:38px`，`.seg button{padding:9px 14px}`。
7. **深浅色都要过。** 用 CSS 变量 + `@media (prefers-color-scheme:dark)`，两种模式下都要肉眼验证。

- [ ] **Step 1: 写 `web/style.css`**

CSS 变量托管配色（`--bg --panel --fg --dim --line --pos --neg --accent`），浅色为默认、`@media (prefers-color-scheme:dark)` 覆盖。布局：`.wrap{max-width:1180px;margin:0 auto;padding:20px 14px 56px}`，`@media (max-width:520px){.wrap{padding:14px 10px 40px}}`。卡片 `.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px}`。图容器 `.chart{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:8px 4px 2px}`，`.chart svg{display:block;width:100%;height:auto;touch-action:pan-y}` —— **注意这里没有 `min-width`，也没有 `overflow-x:auto`**。

- [ ] **Step 2: 写 `web/chart.js`**

导出 `drawLine(el, cfg)` 与 `drawScatter(el, cfg)`。两者共用内部的 `layout(width)`：

```js
// 按容器真实像素宽计算布局。窄屏降密度——这是 3030 页面手机上要横向拖的病根：
// 那版给 svg 设了 min-width:560px 硬撑，正确做法是让图适应屏幕而不是让屏幕适应图。
function layout(w) {
  const narrow = w < 480;
  return {
    W: w,
    H: narrow ? 170 : 220,
    ML: narrow ? 34 : 46,          // 左边距要放得下 Y 轴标签
    MR: 10, MT: 10,
    MB: narrow ? 24 : 28,
    xTicks: narrow ? 3 : 6,
    yTicks: narrow ? 4 : 5,
    fs: narrow ? 9.5 : 10.5,       // 真实 px，不随 viewBox 缩放
  };
}
```

`drawLine` 要点：X 轴按**真实时间**映射而非索引（`gold-basis-monitor` README 的教训：采样频率变化或有采集缺口时，索引等距会把时间轴压扭，出现 `11:05 → 11:35 → 11:58` 这种刻度）；`null` 值断线不连；成本带用半透明 `<rect>` 画在曲线下层；`hk_solo` 时段用底纹 `<rect>` 标出；`origin_spans` 里 `yahoo` 的区间曲线改用虚线 `stroke-dasharray`。

重绘接线：

```js
export function bindResponsive(el, render) {
  let t = null;
  const ro = new ResizeObserver(() => {
    clearTimeout(t);
    t = setTimeout(() => render(el.getBoundingClientRect().width), 90);
  });
  ro.observe(el);
  render(el.getBoundingClientRect().width);
}
```

- [ ] **Step 3: 写 `web/index.html` 与 `web/app.js`**

`index.html` 只放结构：`<meta name="viewport" content="width=device-width,initial-scale=1">`、标题条、实时卡片区、两组 toggle（日基准 K/O、汇率 KRW/HKD）、名义金额选择器、五个图容器、统计表、脚注（含已知限制）。`<script type="module" src="app.js">`。

`app.js` 负责：`fetch('data.json')` 轮询（10 秒）、切长周期时按需 `fetch('data_long.json')`、状态管理（当前口径/名义金额/时间范围）、调用 `chart.js` 渲染五张图：

1. basis 主图 + 成本带 + `hk_solo` 底纹
2. r_7709 与 2×r_hynix 归一叠图
3. 盘口深度与可执行量条形
4. 裸奔段散点（HK 收盘漂移 vs 次日韩国开盘跳空）+ 回归线
5. 长周期日线跟踪误差与累计杠杆衰减

页面顶部固定显示 β 回归结论一句话，例如「实测 β₁=1.98（杠杆倍数）、β₂=0.03（汇率敞口）→ 产品对冲了汇率」。

- [ ] **Step 4: 本地起静态服务并肉眼验收**

```bash
HYNIXMON_DB=/tmp/bf.db HYNIXMON_WEB=$(pwd)/web python3 collector/export_web.py
cd web && python3 -m http.server 8099
```

用浏览器工具在 **375×812（手机）**、**768×1024（平板）**、**桌面** 三个尺寸各截一次图，逐条核对上面 7 条移动端硬要求。特别确认：`document.documentElement.scrollWidth <= window.innerWidth`（无横向滚动）。

- [ ] **Step 5: 提交**

```bash
git add web/
git commit -m "feat(web): 移动端优先的零依赖看板，SVG 按真实像素宽自适应重绘"
```

---

### Task 9: 部署与文档

**Files:**
- Create: `deploy/hynixmon-collector.service`, `deploy/hynixmon-export.service`, `deploy/hynixmon-backfill.timer`, `deploy/hynixmon-backfill.service`, `deploy/nginx.conf.example`, `README.md`

**Interfaces:**
- Consumes: 全部
- Produces: 可部署产物

- [ ] **Step 1: 写 systemd units**

`deploy/hynixmon-collector.service`：`WorkingDirectory=/opt/hynixmon`、`Environment=HYNIXMON_DB=/opt/hynixmon/data/hynixmon.db`、`Environment=HOME=/root`（futu-api 需要 HOME 定位日志目录，systemd 默认不传）、`Environment=PYTHONPATH=/opt/hynixmon`、`ExecStart=/opt/hynixmon/venv/bin/python -m collector.collect`、`Restart=always`、`RestartSec=15`。
`After=network-online.target goldmon-opend.service`、`Wants=network-online.target`、**`Requires=goldmon-opend.service`**（复用而非新起）。

`deploy/hynixmon-export.service`：同样的 Environment，另加 `HYNIXMON_WEB=/var/www/shadowjacob.shop/7709`，`ExecStart=... -m collector.export_web --daemon --every=10`。

`deploy/hynixmon-backfill.service`（`Type=oneshot`）+ `deploy/hynixmon-backfill.timer`（每日 `OnCalendar=*-*-* 09:30:00 UTC`，即 HKT 17:30，港韩都已收盘）做增量回补。

- [ ] **Step 2: 写 nginx 片段**

`deploy/nginx.conf.example`：

```nginx
# 页面是纯静态文件，站点 root 下有 7709/ 目录即可被现有 catch-all 命中。
# 但 data*.json 每 10 秒变一次，必须显式禁缓存——
# 站点上的 00-static-compression.conf 可能对 json 设了长缓存，部署时须核对。
location ~ ^/7709/data.*\.json$ {
    root /var/www/shadowjacob.shop;
    add_header Cache-Control "no-store" always;
}
```

- [ ] **Step 3: 写 README.md**

结构照 `gold-basis-monitor/README.md`：一句话简介 → 为什么需要它（价格水平不可比 + 两条腿交易日错位 1.5h）→ 已观测到的结果（β 回归结论、单腿 14bps vs 双腿 99bps 的成本对比）→ 架构 → 数据源表 → 两套基准口径 → 成本模型（富途费率表）→ 数据模型 → 快速开始 → 部署 → 设计决策与踩过的坑（**含 3030 页面的移动端教训**）→ 已知限制（spec 的 7 条）→ License。

- [ ] **Step 4: 部署到 Vultr**

```bash
ssh vultr 'mkdir -p /opt/hynixmon /var/www/shadowjacob.shop/7709'
rsync -av --exclude data --exclude .git --exclude __pycache__ \
  ~/Documents/Claude/Projects/hynix-basis-monitor/ vultr:/opt/hynixmon/
ssh vultr 'python3 -m venv /opt/hynixmon/venv && \
  /opt/hynixmon/venv/bin/pip install -q pandas numpy futu-api'
ssh vultr 'cd /opt/hynixmon && HYNIXMON_DB=/opt/hynixmon/data/hynixmon.db \
  PYTHONPATH=/opt/hynixmon venv/bin/python -m collector.backfill --full'
ssh vultr 'cp /opt/hynixmon/deploy/*.service /opt/hynixmon/deploy/*.timer /etc/systemd/system/ && \
  systemctl daemon-reload && \
  systemctl enable --now hynixmon-collector hynixmon-export hynixmon-backfill.timer'
ssh vultr 'cp /opt/hynixmon/web/* /var/www/shadowjacob.shop/7709/'
```

**部署前必做**：核对 `/etc/nginx/conf.d/00-static-compression.conf` 是否对 `json` 设了缓存；若是，加上面的 location 块并 `nginx -t && systemctl reload nginx`。

- [ ] **Step 5: 线上验收**

```bash
curl -sS --max-time 15 -o /dev/null -w "%{http_code} %{size_download}\n" https://shadowjacob.shop/7709/
curl -sS --max-time 15 -D- -o /dev/null https://shadowjacob.shop/7709/data.json | grep -i cache-control
ssh vultr 'systemctl is-active hynixmon-collector hynixmon-export; tail -5 /opt/hynixmon/data/collector.log'
```

Expected: 页面 200；`data.json` 响应头含 `Cache-Control: no-store`；两个服务 `active`；采集日志每 10 秒一行且 `err=0`。

- [ ] **Step 6: 提交并推 GitHub**

```bash
git add deploy/ README.md
git commit -m "feat(deploy): systemd units、nginx 片段与项目文档"
gh repo create blzhang/hynix-basis-monitor --public --source=. --push
```

---

## Self-Review

**1. Spec coverage**

| spec 章节 | 落到的 Task |
|---|---|
| 口径（日基准 K/O、汇率 KRW/HKD、恒等式） | Task 6 |
| β 回归测汇率对冲 | Task 6 |
| 成本模型（富途港韩费率、单腿/双腿） | Task 1 |
| 数据源（Naver/Yahoo/富途/frankfurter） | Task 3 |
| 采集节奏（10s 分层、韩休市降频） | Task 4 |
| 数据模型（4 张表、分表存回补） | Task 2 |
| 历史回补（1m 7 天 + 日线 195 天） | Task 5 |
| 对齐误差（age_sec 分层） | Task 4 记录 / Task 6 统计 |
| 输出（5 张图 + 统计） | Task 7 导出 / Task 8 渲染 |
| 部署（systemd、nginx、shadowjacob.shop/7709） | Task 9 |
| 测试（成本、口径恒等式、幂等、离线解析） | Task 1/2/3/5/6/7 |
| 已知限制 7 条 | Task 9 README |

无遗漏。

**2. Placeholder scan**

Task 6 的 `load`/`derive`/`report` 与 Task 7 的 `build` 用要点清单而非完整代码描述，因为它们是对 `gold-basis-monitor` 同名函数的改写，参考实现就在同一台机器的 `~/Documents/Claude/Projects/gold-basis-monitor/collector/` 下。要点清单已逐条给出列名、算法与坑位（`shift(1)` 取上一交易日锚点、`NaN` 转 `None`、真实时间映射 X 轴），不是"TBD"。Task 8 同理，7 条移动端硬要求逐条可验证。

**3. Type consistency**

- `Reading` 字段在 Task 3 定义，Task 2 的 `write_readings` 与 Task 4 消费，字段名一致。
- `store.upsert_bars` 期望的 dict 键与 `sources.parse_yahoo_bars` 产出的键一致，并由 `test_parse_yahoo_bars_键与store对齐` 钉死。
- `costs.single_leg_roundtrip_bps` / `two_leg_roundtrip_bps` 的签名在 Task 1 定义，Task 6 `report` 与 Task 7 `build` 按此调用。
- `analyze.LEVERAGE` 与 `costs.LEVERAGE_DEFAULT` 是两个常量：前者是分析口径的杠杆倍数，后者是成本函数的默认参数，值都是 2.0 但语义不同，刻意不合并。
- 列名 `r_7709_K` / `r_hynix_krw_K` / `r_fx` 在 Task 6 的 `derive` 产出、`regress_beta` 消费，测试里用同名构造。
