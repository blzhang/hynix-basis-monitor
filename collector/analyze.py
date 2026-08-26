"""分析器：只读库，可对任意区间重跑。

口径
  basis(t) = 1e4 · [ r_7709(t) − LEVERAGE · r_hynix(t) ]

  价格水平不可比——7709 只承诺跟踪正股单日收益的 2 倍，
  多日持有会有路径依赖的杠杆衰减。所以只能比日内收益率。

  日基准 K（默认）：两条腿都从"韩国上一次收盘那一刻"起算。
      韩国收盘 = 15:30 KST = 14:30 HKT，是产品 NAV 的真实重置点。
      于是 14:30 HKT 之后锚点滚到当天：这段正股已收盘、r_hynix ≡ 0，
      basis 恰好等于 7709 的裸奔漂移——时段语义由口径自然导出，不需特判。
  日基准 O（对照）：各用各的官方昨收，贴近行情软件显示的涨跌幅。

  汇率 KRW 口径：r_hynix 用 KRW 计价（不含汇率）
  汇率 HKD 口径：r_hynix 折成 HKD（含汇率）

  恒等式 basis_krw − basis_hkd = 2e4 · r_fx · (1 + r_krw)，
  由 fx_identity_residual 断言，是分析层最重要的自检。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3

import numpy as np
import pandas as pd

from collector import costs, store

LEVERAGE = 2.0
HKT = "Asia/Hong_Kong"
DB_PATH = store.DB_PATH

# KRX 收盘 15:30 KST = 14:30 HKT，以 HKT 分钟数表示
KRX_CLOSE_MIN = 14 * 60 + 30
HK_OPEN_MIN, HK_LUNCH_MIN, HK_PM_MIN, HK_CLOSE_MIN = 9 * 60 + 30, 12 * 60, 13 * 60, 16 * 60
KRX_OPEN_MIN = 8 * 60      # 09:00 KST

# β₂（汇率敞口）只由跨日变异识别，交易日少于这个数就不下结论。
# 20 个交易日约一个月，是 6 个日聚类下 CR1 标准误开始有意义的量级。
MIN_DAYS_FOR_FX = 20

# 页面默认用来画成本带的名义金额档位（HKD）
NOTIONAL_TIERS = [100_000, 500_000, 1_000_000, 5_000_000]


# ------------------------------------------------------------- 纯口径函数

def basis_bps(r_prod: float, r_under: float, leverage: float = LEVERAGE):
    """产品日内收益减去 leverage 倍正股日内收益，单位 bps。"""
    return 1e4 * (r_prod - leverage * r_under)


def hkd_return(p, p_ref, fx, fx_ref):
    """正股折成 HKD 后的日内收益。fx 为 KRW→HKD（方向一致即可）。"""
    return (p * fx) / (p_ref * fx_ref) - 1


def fx_identity_residual(basis_krw, basis_hkd, r_fx, r_krw,
                         leverage: float = LEVERAGE):
    """恒等式残差，理论上恒为 0。任何非零都说明口径实现有 bug。"""
    return (basis_krw - basis_hkd) - leverage * 1e4 * r_fx * (1 + r_krw)


def regress_beta(w: pd.DataFrame, regime: str | None = "both") -> dict:
    """r_7709 = α + β₁·r_krw + β₂·r_fx  最小二乘。

    β₁ 应 ≈ LEVERAGE，偏离量即杠杆跟踪误差。
    β₂ ≈ 0 说明产品对冲了汇率；≈1 或 2 说明是裸汇率敞口。
    这条回归让"CSOP 招募书取不到（官网 WAF 403）"从阻塞项变成可测量的结论。

    **只用双开时段**：其余时段总有一条腿是冻结的 ffill 值，
    把它们喂进回归等于用陈旧价拟合，β 会被严重压低。
    """
    cols = ["r_7709_K", "r_hynix_krw_K", "r_fx"]
    none = {"alpha": None, "beta1": None, "beta2": None, "r2": None, "n": 0,
            "se_alpha": None, "se_beta1": None, "se_beta2": None,
            "n_days": 0, "fx_identified": False}
    if not set(cols) <= set(w.columns):
        return none
    if regime is not None and "regime" in w.columns:
        # 用 both_live 而不是裸 regime：假日的冻结价会把 β₁ 拉低 7%
        w = w[both_live_mask(w)] if regime == "both" else w[w.regime == regime]
    d = w[cols].replace([np.inf, -np.inf], np.nan).dropna()
    if len(d) < 10:
        return {**none, "n": int(len(d))}
    X = np.column_stack([np.ones(len(d)), d["r_hynix_krw_K"], d["r_fx"]])
    y = d["r_7709_K"].to_numpy(dtype=float)
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    ss_tot = float(((y - y.mean()) ** 2).sum())
    rss = float((resid ** 2).sum())
    r2 = 1 - rss / ss_tot if ss_tot > 0 else None

    # 标准误必须**按交易日聚类**，不能用 OLS 的 iid 公式。
    #
    # 两个理由，都是实测出来的：
    #   1. 日内残差强自相关（lag-1 ≈ 0.96），把 1400 个点当独立样本
    #      会把标准误压到真实值的 1/5
    #   2. r_fx 的变异 96% 来自跨日（跨日 σ=35bps vs 日内 11.8bps），
    #      所以 β₂ 的有效样本量是**交易日数**而不是数据点数。
    #      14 天窗口只有 6 个交易日 —— 这个量级下 β₂ 根本不可识别。
    #      实测：仅仅把日锚点修正一分钟，β₂ 就从 +0.03 跳到 +0.63。
    #
    # 聚类稳健（CR1）：V = (X'X)⁻¹ [Σ_g X_g'u_g u_g'X_g] (X'X)⁻¹ · G/(G-1) · (n-1)/(n-k)
    se = [None, None, None]
    day = pd.Index(d.index.tz_convert(HKT).strftime("%Y-%m-%d")) \
        if isinstance(d.index, pd.DatetimeIndex) else pd.Index(["_"] * len(d))
    n_days = int(day.nunique())
    k = X.shape[1]
    if len(d) > k:
        try:
            XtX_inv = np.linalg.inv(X.T @ X)
            if n_days >= 2:
                meat = np.zeros((k, k))
                for g in day.unique():
                    m = np.asarray(day == g)
                    Xg, ug = X[m], resid[m]
                    sc = Xg.T @ ug
                    meat += np.outer(sc, sc)
                adj = (n_days / (n_days - 1)) * ((len(d) - 1) / (len(d) - k))
                cov = XtX_inv @ meat @ XtX_inv * adj
            else:
                # 没有日期信息（构造数据/单日窗口）时退回经典 iid 公式。
                # 它会低估真实不确定度，所以 fx_identified 仍然是 False。
                cov = XtX_inv * (rss / (len(d) - k))
            se = [float(np.sqrt(max(v, 0))) for v in np.diag(cov)]
        except np.linalg.LinAlgError:
            pass

    # β₂ 只有跨日变异能识别。交易日太少时不下结论，而不是给个自信的错数。
    fx_identified = bool(n_days >= MIN_DAYS_FOR_FX and se[2])
    return {"alpha": float(coef[0]), "beta1": float(coef[1]),
            "beta2": float(coef[2]), "r2": r2, "n": int(len(d)),
            "n_days": n_days, "fx_identified": fx_identified,
            "se_alpha": se[0], "se_beta1": se[1], "se_beta2": se[2]}


def depth_executable(depth5, notional_hkd: float) -> dict:
    """按五档吃单，回答"这个偏离能做多少钱"。

    depth5 形如 [[price, volume], ...]，已按价格优先排好。
    深度不足时只填部分，filled_hkd < notional_hkd —— 这本身就是结论。
    """
    if depth5 is None or len(depth5) == 0 or notional_hkd <= 0:
        return {"filled_hkd": 0.0, "vwap": None, "slippage_bps": None}
    top = float(depth5[0][0])
    need, cost, shares = float(notional_hkd), 0.0, 0.0
    for lvl in depth5:
        px, vol = float(lvl[0]), float(lvl[1])
        if px <= 0:
            continue
        take = min(vol, need / px)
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


# --------------------------------------------------- 韩国日锚点与时段标签

MAX_REF_GAP_DAYS = 5      # 覆盖周末 + 1 天假期；超过即判为数据缺口


def _within_gap(anchor: str | None, day: str,
                max_gap: int = MAX_REF_GAP_DAYS) -> bool:
    """锚点离当日太远说明中间有数据缺口，宁可给 NaN 也不给错值。

    实测教训：Yahoo 日线缺了 7709.HK 的 2026-08-25 一根，
    "取上一交易日"静默回退到 08-24，口径 O 整体错 200+bps 且毫无提示。
    """
    if anchor is None:
        return False
    d0 = dt.date.fromisoformat(anchor)
    d1 = dt.date.fromisoformat(day)
    return 0 <= (d1 - d0).days <= max_gap


def korea_anchor_date(idx: pd.DatetimeIndex, available: list[str]) -> list:
    """每个时刻对应的"韩国上一次收盘"所在日期。

    14:30 HKT（韩国收盘）之前 → 前一个有锚点的交易日
    14:30 HKT 之后           → 当天（韩国已收盘，新的韩国交易日开始）

    available 传 daily_ref 里实际有锚点的日期列表，
    这样韩国节假日会被自然跳过，不需要单独维护假日表。
    """
    avail = sorted(available)
    t = idx.tz_convert(HKT)
    out = []
    for stamp in t:
        day = stamp.strftime("%Y-%m-%d")
        mins = stamp.hour * 60 + stamp.minute
        if mins >= KRX_CLOSE_MIN:
            cand = [d for d in avail if d <= day]
        else:
            cand = [d for d in avail if d < day]
        a = cand[-1] if cand else None
        out.append(a if _within_gap(a, day) else None)
    return out


def regime_of(idx: pd.DatetimeIndex) -> list[str]:
    """时段标签。两条腿的交易日错位 1.5 小时，必须显式分段统计。

    pre_hk   08:00-09:30  正股开、7709 未开
    both     09:30-12:00 / 13:00-14:30  双开
    hk_lunch 12:00-13:00  HK 午休、正股照常（KRX 无午休）
    hk_solo  14:30-16:00  正股已收盘、7709 独自裸奔
    closed   其余
    """
    t = idx.tz_convert(HKT)
    out = []
    for stamp in t:
        mins = stamp.hour * 60 + stamp.minute
        if stamp.dayofweek >= 5:
            out.append("closed")
        elif KRX_OPEN_MIN <= mins < HK_OPEN_MIN:
            out.append("pre_hk")
        elif HK_OPEN_MIN <= mins < HK_LUNCH_MIN or HK_PM_MIN <= mins < KRX_CLOSE_MIN:
            out.append("both")
        elif HK_LUNCH_MIN <= mins < HK_PM_MIN:
            out.append("hk_lunch")
        elif KRX_CLOSE_MIN <= mins < HK_CLOSE_MIN:
            out.append("hk_solo")
        else:
            out.append("closed")
    return out


def _at_time_of_day(s: pd.Series, minute_of_day: int) -> pd.Series:
    """每个交易日在 minute_of_day（HKT 分钟数）那一刻的值。

    取该时刻之前最近的一个观测。用于把锚点汇率对齐到锚定时刻——
    FX 是 24 小时市场，取"当日最后一个"会与锚点差好几个小时。
    """
    t = s.index.tz_convert(HKT)
    mins = t.hour * 60 + t.minute
    day = pd.Index(t.strftime("%Y-%m-%d"))
    mask = np.asarray(mins <= minute_of_day)
    sub = s[mask]
    if sub.empty:
        return pd.Series(dtype=float)
    return sub.groupby(day[mask]).last()


# 两条腿都必须在这个时限内有过真观测，该行才算"双开且两边都活着"。
# 覆盖 HK 午休（60 分钟）之外的正常缺格，但认得出整天冻结的公众假期。
MAX_OBS_STALE_SEC = 15 * 60


def both_live_mask(w: pd.DataFrame) -> pd.Series:
    """双开时段，且两条腿都有新鲜观测。统计与 β 回归只用这批行。

    只靠 regime=='both' 不够：港股公众假期当天 FX（24h 源）照样产行，
    7709 的价被 ffill 冻结成常数却仍被标成 both。
    """
    if "regime" not in w.columns:
        return pd.Series(True, index=w.index)
    m = w.regime == "both"
    for c in ("stale_7709_sec", "stale_hynix_sec"):
        if c in w.columns:
            m &= w[c] <= MAX_OBS_STALE_SEC
    return m


def tradeable_mask(w: pd.DataFrame) -> pd.Series:
    """至少有一个市场在交易的时刻。

    隔夜与周末（regime='closed'）两条腿价格都冻结，ffill 会把同一个数
    重复几千遍；混进汇总统计会彻底压垮均值与 σ。这些点必须排除。
    """
    if "regime" not in w.columns:
        return pd.Series(True, index=w.index)
    return w.regime != "closed"


def observed_stale_seconds(s: pd.Series) -> pd.Series:
    """距上一次**真观测**过去了多少秒（在 ffill 之前调用）。

    与 stale_seconds 的区别：那个量的是"值没变多久"，这个量的是
    "多久没拿到新数据"。港股假期里前者可能是 0（因为根本没有新行），
    后者会一路涨——这才是判断该行能不能进统计的依据。
    """
    t = pd.Series(s.index.map(pd.Timestamp.timestamp), index=s.index)
    seen = t.where(s.notna()).ffill()
    return (t - seen).fillna(np.inf)


def _extend_anchor(ref: pd.Series, px: pd.Series | None,
                   idx: pd.DatetimeIndex) -> pd.Series:
    """daily_ref 缺某日锚点时，用窗口内数据在 14:30 HKT 处补出来。

    daily_ref 优先——它来自官方日线，比盘中推导权威。
    """
    if px is None or px.empty:
        return ref
    derived = _at_time_of_day(px.dropna(), KRX_CLOSE_MIN)
    if derived.empty:
        return ref
    missing = derived.index.difference(ref.index)
    if not len(missing):
        return ref
    return pd.concat([ref, derived.loc[missing]]).sort_index()


def clip_age(s: pd.Series) -> pd.Series:
    """陈旧度无负数语义。负值来自时钟偏差与源时间戳的定义差异。"""
    return s.clip(lower=0)


def stale_seconds(s: pd.Series) -> pd.Series:
    """价格连续多少秒没变。

    这才是正股报价的真陈旧度。Naver 的 localTradedAt 带微秒，
    实测 age_sec 常为负——说明它是**响应生成时刻**而非最后成交时刻，
    age_sec 量到的是网络延迟加时钟偏差，不是报价新鲜度。
    所以真陈旧度只能从我们自己的采样序列推。
    """
    changed = s.ne(s.shift())
    grp = changed.cumsum()
    t = pd.Series(s.index.map(pd.Timestamp.timestamp), index=s.index)
    return t - t.groupby(grp).transform("first")


# ------------------------------------------------------------------- 读库

def _empty():
    return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()


def load_live(db: str, since: str | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """自采数据（snapshots + book_ticks）→ 统一中间表。"""
    if not os.path.exists(db):
        return pd.DataFrame(), pd.DataFrame()
    conn = sqlite3.connect(db)
    has = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'"
                       " AND name='snapshots'").fetchone()[0]
    if not has:
        conn.close()
        return pd.DataFrame(), pd.DataFrame()
    q = "SELECT slot_ts, source, value, age_sec, meta, error FROM snapshots"
    params: list = []
    if since:
        q += " WHERE slot_ts >= ?"
        params.append(int(pd.Timestamp(since, tz="UTC").timestamp()))
    snap = pd.read_sql_query(q, conn, params=params)
    # book_ticks 只用于报数量。7709 盘口极活（实测 10 分钟 1000+ 笔），
    # 全表扫描会随时间线性拖慢每 10 秒一轮的导出器。
    tq = "SELECT ts, bid, ask, bid_vol, ask_vol FROM book_ticks"
    tp: list = []
    if since:
        tq += " WHERE ts >= ?"
        tp.append(float(pd.Timestamp(since, tz="UTC").timestamp()))
    ticks = pd.read_sql_query(tq, conn, params=tp)
    conn.close()
    if snap.empty:
        return pd.DataFrame(), ticks

    ok = snap[snap.error.isna() & snap.value.notna()]
    if ok.empty:
        return pd.DataFrame(), ticks
    wide = ok.pivot_table(index="slot_ts", columns="source", values="value",
                          aggfunc="last")
    age = ok.pivot_table(index="slot_ts", columns="source", values="age_sec",
                         aggfunc="last")
    # pivot_table 会丢掉值全为 NaN 的整行。富途盘口三个源没有 source_ts
    # （age_sec 恒为 NULL），而它们才是每轮必采的源，于是 age 的行数远少于 wide。
    # 直接 age.index = wide.index 会 ValueError: Length mismatch。
    # 必须按 slot_ts 对齐后再转 DatetimeIndex。
    age = age.reindex(wide.index)
    idx = pd.to_datetime(wide.index, unit="s", utc=True).tz_convert(HKT)
    wide.index = idx
    age.index = idx

    w = pd.DataFrame(index=wide.index)
    if {"futu_7709_bid", "futu_7709_ask"} <= set(wide.columns):
        w["bid_7709"] = wide["futu_7709_bid"]
        w["ask_7709"] = wide["futu_7709_ask"]
        w["mid_7709"] = (w.bid_7709 + w.ask_7709) / 2
    for src, col in (("naver_hynix_last", "hynix_krw"),
                     ("naver_hynix_prev_close", "hynix_prev_krw"),
                     ("fx_usdkrw", "usdkrw"), ("fx_usdhkd", "usdhkd"),
                     ("futu_7709_prev_close", "prev_7709_hkex")):
        if src in wide.columns:
            w[col] = wide[src]
    if "naver_hynix_last" in age.columns:
        w["hynix_age_raw"] = age["naver_hynix_last"]
    w["origin"] = "live"
    return w, ticks


def load_bars(db: str, interval: str, since: str | None = None) -> pd.DataFrame:
    """回补数据（bars）→ 同一张统一中间表。

    origin='yahoo' 全程带着，页面据此把回补段画成虚线——
    分辨率与价格类型都与自采不同，绝不能让读者误以为同源。
    """
    if not os.path.exists(db):
        return pd.DataFrame()
    conn = sqlite3.connect(db)
    has = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'"
                       " AND name='bars'").fetchone()[0]
    if not has:
        conn.close()
        return pd.DataFrame()
    q = "SELECT ts, symbol, c FROM bars WHERE interval = ?"
    params: list = [interval]
    if since:
        q += " AND ts >= ?"
        params.append(int(pd.Timestamp(since, tz="UTC").timestamp()))
    df = pd.read_sql_query(q, conn, params=params)
    conn.close()
    if df.empty:
        return pd.DataFrame()
    wide = df.pivot_table(index="ts", columns="symbol", values="c", aggfunc="last")
    wide.index = pd.to_datetime(wide.index, unit="s", utc=True).tz_convert(HKT)
    w = pd.DataFrame(index=wide.index)
    ren = {"7709.HK": "mid_7709", "000660.KS": "hynix_krw",
           "USDKRW=X": "usdkrw", "USDHKD=X": "usdhkd"}
    for sym, col in ren.items():
        if sym in wide.columns:
            w[col] = wide[sym]
    w["origin"] = "yahoo"
    return w


def load_refs(db: str) -> pd.DataFrame:
    if not os.path.exists(db):
        return pd.DataFrame()
    conn = sqlite3.connect(db)
    has = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'"
                       " AND name='daily_ref'").fetchone()[0]
    if not has:
        conn.close()
        return pd.DataFrame()
    df = pd.read_sql_query(
        "SELECT trade_date, symbol, ref_kind, value FROM daily_ref", conn)
    conn.close()
    return df


def load(db: str = DB_PATH, since: str | None = None, interval: str = "1m"):
    """统一入口：自采优先，回补补齐早期区间。

    两者按时间戳合并，同一时刻自采覆盖回补（自采是盘口中价，更准）。
    """
    live, ticks = load_live(db, since)
    bars = load_bars(db, interval, since)
    refs = load_refs(db)
    if live.empty and bars.empty:
        return pd.DataFrame(), ticks, refs
    if live.empty:
        w = bars
    elif bars.empty:
        w = live
    else:
        cut = live.index.min()
        w = pd.concat([bars[bars.index < cut], live]).sort_index()
    return w, ticks, refs


# ----------------------------------------------------------------- 口径换算

def derive(w: pd.DataFrame, refs: pd.DataFrame,
           leverage: float = LEVERAGE) -> pd.DataFrame:
    """派生四条 basis 及其中间量。"""
    if w.empty:
        return w
    w = w.copy()

    # ffill 之前先记下哪些行是**真观测**。港股公众假期当天，FX（24h 源）
    # 照样每分钟产生一行，ffill 会把 7709 的价冻结成常数，而 regime_of
    # 只按星期几排除周末，于是整个假日被当成"双开"进了统计与 β 回归。
    # 实测一个假日就能把 β₁ 从 1.981 拉到 1.845，而 β₁ 是 README 的头号结论。
    for src, out in (("mid_7709", "stale_7709_sec"), ("hynix_krw", "stale_hynix_sec")):
        if src in w.columns:
            w[out] = observed_stale_seconds(w[src])

    # 慢变量前向填充。FX 是日频/分钟频源，7709 昨收是常量，
    # 对它们 ffill 是正确语义而不是掩盖缺失。
    for c in ("usdkrw", "usdhkd", "prev_7709_hkex", "hynix_prev_krw"):
        if c in w.columns:
            w[c] = w[c].ffill()
    # 正股与 7709 价格也要 ffill：两者交易时段不同，
    # 缺格时用最后已知价才是市场真实状态（休市 = 价格冻结）。
    for c in ("mid_7709", "hynix_krw", "bid_7709", "ask_7709"):
        if c in w.columns:
            w[c] = w[c].ffill()

    if {"bid_7709", "ask_7709"} <= set(w.columns):
        w["spread_7709_bps"] = (w.ask_7709 - w.bid_7709) / w.mid_7709 * 1e4
    if "hynix_age_raw" in w.columns:
        w["hynix_age"] = clip_age(w["hynix_age_raw"])
    if "hynix_krw" in w.columns:
        w["hynix_stale_sec"] = stale_seconds(w["hynix_krw"])

    # KRW → HKD。usdhkd / usdkrw = HKD per KRW
    if {"usdkrw", "usdhkd"} <= set(w.columns):
        w["fx_krwhkd"] = w.usdhkd / w.usdkrw

    w["regime"] = regime_of(w.index)

    if refs.empty:
        return w

    piv = refs.pivot_table(index="trade_date", columns=["symbol", "ref_kind"],
                           values="value", aggfunc="last")

    def ref_series(symbol, kind):
        col = (symbol, kind)
        return piv[col].dropna() if col in piv.columns else pd.Series(dtype=float)

    hk_k = ref_series("7709.HK", "hk_at_krx_close")
    hk_o = ref_series("7709.HK", "hkex_close")
    kr_c = ref_series("000660.KS", "krx_close")

    # 当天韩国已收盘、但夜里的回补还没跑时，daily_ref 里没有今天的锚点，
    # korea_anchor_date 会退回昨天（1 天 < 5 天护栏，不报警），
    # 于是裸奔段的 basis 从"当天 14:30 起的漂移"静默变成"两日累计"，
    # 实测差 74 bps —— 而裸奔段正是本项目最重要的观测对象。
    # 所以窗口内数据能自己算出锚点时就补上，daily_ref 优先。
    hk_k = _extend_anchor(hk_k, w.get("mid_7709"), w.index)
    kr_c = _extend_anchor(kr_c, w.get("hynix_krw"), w.index)

    # --- 口径 K：韩国日对齐。锚日由 korea_anchor_date 决定
    common = sorted(set(hk_k.index) & set(kr_c.index))
    if common:
        anchor = korea_anchor_date(w.index, common)
        w["anchor_K"] = anchor
        w["ref_7709_K"] = [hk_k.get(a) if a else np.nan for a in anchor]
        w["ref_hynix_K"] = [kr_c.get(a) if a else np.nan for a in anchor]

    # --- 口径 O：各自官方昨收，按日历日取严格早于当日的最近一条
    day = pd.Index(w.index.tz_convert(HKT).strftime("%Y-%m-%d"))

    def prev_by_day(series):
        """严格早于当日的最近一条。带缺口护栏：太远就给 NaN，不给错值。"""
        avail = sorted(series.index)
        out = []
        for d in day:
            cand = [x for x in avail if x < d]
            a = cand[-1] if cand else None
            out.append(series.get(a) if _within_gap(a, d) else np.nan)
        return out

    if len(hk_o):
        w["ref_7709_O"] = prev_by_day(hk_o)
    if len(kr_c):
        w["ref_hynix_O"] = prev_by_day(kr_c)

    # 汇率的锚点必须取"锚定时刻"的汇率，不能取当日最后一个。
    # FX 是 24 小时市场，当日最后一个值在 23:59 HKT，
    # 与 14:30 HKT 的锚点差 9.5 小时——用错会把一整晚的汇率漂移
    # 灌进 HKD 口径，β₂ 直接变成垃圾。
    if "fx_krwhkd" in w.columns:
        if "anchor_K" in w.columns:
            fx_at_krx = _at_time_of_day(w["fx_krwhkd"], KRX_CLOSE_MIN)
            w["ref_fx_K"] = [fx_at_krx.get(a) if a else np.nan
                             for a in w["anchor_K"]]
        # 口径 O 的正股腿用 KRX 14:30 收盘，汇率锚点必须对齐到同一时刻，
        # 用 HK 16:00 的汇率会错配 1.5 小时（实测平移 ±58bps）。
        # 并且只取真实韩国交易日：prev_by_day 按日历日回退，
        # 而 w 里有周末行（FX 是 24h 源），周一会取到周六的汇率（−37.9bps）。
        fx_at_krx = _at_time_of_day(w["fx_krwhkd"], KRX_CLOSE_MIN)
        if len(kr_c):
            fx_at_krx = fx_at_krx[fx_at_krx.index.isin(kr_c.index)]
        w["ref_fx_O"] = prev_by_day(fx_at_krx)

    for tag in ("K", "O"):
        rp, rh = f"ref_7709_{tag}", f"ref_hynix_{tag}"
        if rp in w.columns and "mid_7709" in w.columns:
            w[f"r_7709_{tag}"] = w.mid_7709 / w[rp] - 1
        if rh in w.columns and "hynix_krw" in w.columns:
            w[f"r_hynix_krw_{tag}"] = w.hynix_krw / w[rh] - 1
        rfx = f"ref_fx_{tag}"
        if (rh in w.columns and "hynix_krw" in w.columns
                and rfx in w.columns and "fx_krwhkd" in w.columns):
            w[f"r_hynix_hkd_{tag}"] = hkd_return(
                w.hynix_krw, w[rh], w.fx_krwhkd, w[rfx])
        for ccy in ("krw", "hkd"):
            rc = f"r_hynix_{ccy}_{tag}"
            if f"r_7709_{tag}" in w.columns and rc in w.columns:
                w[f"basis_{tag}_{ccy}"] = basis_bps(
                    w[f"r_7709_{tag}"], w[rc], leverage)

    # r_fx 用口径 K 的锚点，供 β 回归
    if "ref_fx_K" in w.columns and "fx_krwhkd" in w.columns:
        w["r_fx"] = w.fx_krwhkd / w.ref_fx_K - 1

    # 恒等式自检：非零即口径实现有 bug
    if {"basis_K_krw", "basis_K_hkd", "r_fx", "r_hynix_krw_K"} <= set(w.columns):
        w["fx_resid"] = fx_identity_residual(
            w.basis_K_krw, w.basis_K_hkd, w.r_fx, w.r_hynix_krw_K, leverage)
    return w


def cost_band_bps(w: pd.DataFrame, notional_hkd: float = 500_000) -> float:
    """单腿往返成本带半宽（bps）。用最新盘口；无盘口时按 1 tick 估。"""
    bid = ask = None
    if {"bid_7709", "ask_7709"} <= set(w.columns):
        s = w[["bid_7709", "ask_7709"]].dropna()
        if len(s):
            bid, ask = float(s.bid_7709.iloc[-1]), float(s.ask_7709.iloc[-1])
    if bid is None or ask is None:
        px = float(w.mid_7709.dropna().iloc[-1]) if "mid_7709" in w.columns and w.mid_7709.notna().any() else 38.5
        bid, ask = px - 0.01, px + 0.01
    return costs.single_leg_roundtrip_bps(notional_hkd, bid, ask)


# ----------------------------------------------------------------- 报告

def fmt_stats(s: pd.Series) -> str:
    s = s.replace([np.inf, -np.inf], np.nan).dropna()
    if len(s) < 2:
        return f"n={len(s):<5} (样本不足)"
    return (f"n={len(s):<5} mean={s.mean():+8.1f} σ={s.std():7.1f} "
            f"p5={s.quantile(.05):+8.1f} p50={s.median():+8.1f} "
            f"p95={s.quantile(.95):+8.1f} |max|={s.abs().max():7.1f}")


def report(db: str = DB_PATH, since: str | None = None,
           interval: str = "1m") -> None:
    w, ticks, refs = load(db, since, interval)
    if w.empty:
        print(f"暂无数据：{db}")
        print("先运行 collector/backfill.py 回补，或 collector/collect.py 采集。")
        return
    w = derive(w, refs)

    full = w
    w = w[tradeable_mask(w)]
    if w.empty:
        print("区间内没有任何市场开市的时刻。")
        return

    span = f"{w.index.min():%Y-%m-%d %H:%M} → {w.index.max():%Y-%m-%d %H:%M} HKT"
    print("=" * 84)
    print(f"7709.HK vs SK hynix 基差报告   {len(w)} 个开市数据点"
          f"（全量 {len(full)}，已剔除双市场休市）   {span}")
    print("=" * 84)

    if "origin" in w.columns:
        oc = w.origin.value_counts()
        print("\n【数据来源】" + "  ".join(f"{k}={v}" for k, v in oc.items())
              + "   （yahoo=回补，live=自采，两者分辨率与价格类型不同）")

    both = w[both_live_mask(w)]
    print(f"\n【1. 四条 basis (bps)】杠杆={LEVERAGE}，仅双开且两腿新鲜 n={len(both)}")
    print("  （非双开时段总有一条腿是冻结值，单列在第 3 节）")
    for tag, tl in (("K", "韩国日对齐"), ("O", "各自官方昨收")):
        for ccy, cl in (("krw", "KRW口径"), ("hkd", "HKD口径")):
            col = f"basis_{tag}_{ccy}"
            if col in both.columns:
                print(f"  {tl}/{cl:8s} {fmt_stats(both[col])}")

    if "fx_resid" in w.columns:
        r = w.fx_resid.replace([np.inf, -np.inf], np.nan).dropna()
        if len(r):
            flag = "OK" if r.abs().max() < 1e-6 else "!!! 口径实现有 bug"
            print(f"\n  汇率恒等式残差 |max| = {r.abs().max():.3e}   {flag}")

    b = regress_beta(w, regime="both")
    print(f"\n【2. β 回归】 r_7709 = α + β₁·r_krw + β₂·r_fx   （仅双开时段）")
    if b["beta1"] is None:
        print(f"  样本不足 (n={b['n']})")
    else:
        print(f"  n={b['n']}  α={b['alpha']:+.5f}  β₁={b['beta1']:.3f}  "
              f"β₂={b['beta2']:+.3f}  R²={b['r2']:.4f}")
        print(f"  → 杠杆倍数实测 {b['beta1']:.2f}（名义 {LEVERAGE}）")
        se1, se2 = b.get("se_beta1"), b.get("se_beta2")
        print(f"  标准误按交易日聚类（G={b['n_days']} 天，日内残差 lag-1 自相关 ≈0.96）")
        if se1:
            print(f"  → 杠杆 β₁ = {b['beta1']:.3f} ± {se1:.3f} (1σ)")
        if not b.get("fx_identified"):
            print(f"  → 汇率 β₂ = {b['beta2']:+.3f}"
                  + (f" ± {se2:.3f}" if se2 else "")
                  + f"：**不可识别**，只有 {b['n_days']} 个交易日")
            print(f"     r_fx 的变异几乎全部来自跨日，有效样本量是交易日数而非数据点数。")
            print(f"     需要至少 {MIN_DAYS_FOR_FX} 个交易日才谈得上判断汇率是否对冲。")
        elif se2:
            print(f"  → 汇率 β₂ = {b['beta2']:+.3f} ± {se2:.3f} (1σ)：" + (
                "与 0 无显著差异 → 产品对冲了汇率" if abs(b["beta2"]) < 2 * se2
                else "显著非零 → 存在裸汇率敞口"))

    if "regime" in w.columns and "basis_K_krw" in w.columns:
        print("\n【3. 按时段分组 basis_K_krw (bps)】两条腿交易日错位 1.5h")
        order = ["pre_hk", "both", "hk_lunch", "hk_solo", "closed"]
        label = {"pre_hk": "正股开/7709未开", "both": "双开",
                 "hk_lunch": "HK午休/正股开", "hk_solo": "正股收/7709裸奔",
                 "closed": "均休市"}
        for g in order:
            sub = w[w.regime == g]
            if len(sub):
                print(f"  {label[g]:20s} {fmt_stats(sub.basis_K_krw)}")

    if "hynix_stale_sec" in w.columns and "basis_K_krw" in w.columns:
        st = w.hynix_stale_sec
        print("\n【4. 按正股报价陈旧度分层 basis_K_krw (bps)】")
        print("  Naver 的 localTradedAt 是响应生成时刻不是成交时刻，")
        print("  所以陈旧度从我们自己的采样序列推（价格连续多少秒没变）")
        for lab, mask in (("新鲜 (<60s) ", st < 60), ("陈旧 (>300s)", st > 300)):
            sub = both[mask.reindex(both.index, fill_value=False)]
            if len(sub):
                print(f"  {lab}  {fmt_stats(sub.basis_K_krw)}")

    if "spread_7709_bps" in w.columns and w.spread_7709_bps.notna().any():
        sp = w.spread_7709_bps.dropna()
        print(f"\n【5. 7709 盘口】\n  spread(bps): {fmt_stats(sp)}")

    print("\n【6. 成本带与穿带频次】富途费率，单腿往返（只做 7709）")
    for n in NOTIONAL_TIERS:
        band = cost_band_bps(w, n)
        line = f"  名义 {n:>9,} HKD  往返 {band:5.1f} bps"
        if "basis_K_krw" in both.columns:
            s = both.basis_K_krw.dropna()
            if len(s):
                out = (s.abs() > band).mean() * 100
                line += f"   |basis| 穿带占比 {out:5.1f}%"
        print(line)

    if len(ticks):
        print(f"\n【7. 盘口旁录】共 {len(ticks)} 笔真实变动")

    print("\n" + "=" * 84)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--since", default=None, help="起始时间，如 2026-08-20")
    ap.add_argument("--interval", default="1m", choices=["1m", "1d"])
    a = ap.parse_args()
    report(a.db, a.since, a.interval)
