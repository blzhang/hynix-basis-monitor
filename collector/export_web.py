"""导出看板数据。复用 analyze.py 的口径，保证页面与命令行报告同源。

产出两个文件：
  data.json       最近 RECENT_H 小时，全分辨率  —— 页面默认加载，高频刷新
  data_long.json  最近 LONG_D 天，降采样到 1 分钟 —— 切长周期时按需加载
分开是因为全分辨率长周期的 JSON 会到 MB 级，没必要每次刷新都传。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import sys
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import analyze as A       # noqa: E402
from collector import costs              # noqa: E402

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.environ.get("HYNIXMON_WEB", os.path.join(_REPO, "web"))
RECENT_H = 8         # 全分辨率窗口（小时）
# 短窗口必须多加载几天才能算出口径锚点：锚点汇率取的是"锚定日 14:30 HKT
# 那一刻"的值，只加载 8 小时的话锚定日根本不在窗口里，ref_fx_K 会全是 NaN，
# β 回归直接拿不到样本。加载宽、切片窄。
# 必须 > analyze.MAX_REF_GAP_DAYS，否则锚定日落在加载窗口外，
# ref_fx_K 全 NaN → β 回归静默 n=0，页面只显示"样本不足"而不报错。
LOAD_PAD_H = 24 * (A.MAX_REF_GAP_DAYS + 3)
LONG_D = 14          # 长周期窗口（天）
LONG_RULE = "1min"   # 长周期降采样粒度

# 长窗口的 β 由 run_long 算一次，两个文件共用。
# 短窗口 r_fx 几乎不动，β₂ 识别不出来（实测 8h 给 +0.50±0.19、
# 14d 给 +0.003±0.059），只用各自窗口的 β 会让页面结论随范围翻转。
# 这与 gold-basis-monitor 里"含金量 k 必须全局统一"是同一个教训。
_BETA_LONG: dict | None = None

BASIS_KEYS = ["K_krw", "K_hkd", "O_krw", "O_hkd"]
BASIS_LABEL = {
    "K_krw": ["韩国日对齐 · KRW", "#3b82f6"],
    "K_hkd": ["韩国日对齐 · HKD", "#8b5cf6"],
    "O_krw": ["各自官方昨收 · KRW", "#f59e0b"],
    "O_hkd": ["各自官方昨收 · HKD", "#ef4444"],
}
# 页面上直接透出的标量列
PX_COLS = [("mid_7709", "mid_7709", 3), ("hynix_krw", "hynix_krw", 0),
           ("fx_krwhkd", "fx_krwhkd", 8), ("spread_7709_bps", "spread_7709", 2),
           ("hynix_stale_sec", "hynix_stale", 0),
           ("r_7709_K", "r_7709_K", 6), ("r_hynix_krw_K", "r_hynix_K", 6)]


def clean(seq, nd=3) -> list:
    """NaN/Inf → None。

    json.dumps 默认会写出 NaN / Infinity 字面量，那不是合法 JSON，
    浏览器 JSON.parse 直接抛错。必须在这里清干净。
    """
    out = []
    for v in seq:
        if v is None:
            out.append(None)
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            out.append(None)
            continue
        out.append(None if (math.isnan(f) or math.isinf(f)) else round(f, nd))
    return out


def origin_spans(w: pd.DataFrame) -> list[dict]:
    """把连续同来源的区间压成段，页面据此把回补段画成虚线。

    回补（yahoo，1m 成交收盘）与自采（live，10s 盘口中价）
    分辨率与价格类型都不同，绝不能让读者误以为同源。
    """
    if w.empty or "origin" not in w.columns:
        return []
    o = w["origin"].astype(str)
    grp = (o != o.shift()).cumsum()
    spans = []
    for _, sub in w.groupby(grp, sort=True):
        spans.append({"origin": str(sub["origin"].iloc[0]),
                      "from": int(sub.index[0].timestamp()),
                      "to": int(sub.index[-1].timestamp()),
                      "n": int(len(sub))})
    return spans


def _cost_rows(w: pd.DataFrame) -> list[dict]:
    """各名义档位的往返成本。页面切档位时不用重算。"""
    bid = ask = None
    if {"bid_7709", "ask_7709"} <= set(w.columns):
        s = w[["bid_7709", "ask_7709"]].dropna()
        if len(s):
            bid, ask = float(s.bid_7709.iloc[-1]), float(s.ask_7709.iloc[-1])
    if bid is None:
        px = 38.5
        if "mid_7709" in w.columns and w.mid_7709.notna().any():
            px = float(w.mid_7709.dropna().iloc[-1])
        bid, ask = px - 0.01, px + 0.01

    kr_px, fx = 1_700_000.0, None
    if "hynix_krw" in w.columns and w.hynix_krw.notna().any():
        kr_px = float(w.hynix_krw.dropna().iloc[-1])
    if "fx_krwhkd" in w.columns and w.fx_krwhkd.notna().any():
        fx = float(w.fx_krwhkd.dropna().iloc[-1])
    krw_per_hkd = (1 / fx) if fx else 176.8

    rows = []
    for n in A.NOTIONAL_TIERS:
        rows.append({
            "notional": n,
            "single_bps": round(costs.single_leg_roundtrip_bps(n, bid, ask), 2),
            "two_leg_bps": round(costs.two_leg_roundtrip_bps(
                n, bid, ask, kr_px - 1000, kr_px, krw_per_hkd), 2),
        })
    return rows


def solo_scatter(refs: pd.DataFrame) -> list[dict]:
    """裸奔段漂移 vs 次日韩国跳空。本项目最重要的观测对象。

    drift  = 7709 从 14:30 HKT（韩国收盘）到 16:00 HKT（HK 收盘）的涨跌
    next   = 正股次一交易日收盘相对当日收盘的涨跌
    若 drift 能预告 next，说明 HK 盘后这 1.5 小时在为韩国次日定价。
    """
    if refs.empty:
        return []
    piv = refs.pivot_table(index="trade_date", columns=["symbol", "ref_kind"],
                           values="value", aggfunc="last")

    def col(sym, kind):
        c = (sym, kind)
        return piv[c] if c in piv.columns else pd.Series(dtype=float)

    k = col("7709.HK", "hk_at_krx_close")
    o = col("7709.HK", "hkex_close")
    kr_c = col("000660.KS", "krx_close").dropna().sort_index()
    kr_o = col("000660.KS", "krx_open").dropna().sort_index()
    out = []
    for d in sorted(set(k.dropna().index) & set(o.dropna().index)):
        drift = float(o[d]) / float(k[d]) - 1
        gap = nxt_close = None
        nxt = [x for x in kr_c.index if x > d]
        if nxt and d in kr_c.index:
            n0 = nxt[0]
            # 缺口护栏：跨了太多日历日说明中间有数据缺失，
            # 那不是"次日跳空"而是几周的累计涨幅
            if (dt.date.fromisoformat(n0) - dt.date.fromisoformat(d)).days <= 5:
                nxt_close = float(kr_c[n0]) / float(kr_c[d]) - 1
                if n0 in kr_o.index:
                    # 真·开盘跳空。用次日收盘会把次日一整天的行情算进来——
                    # 实测 6 天样本里有 3 天两者符号相反。
                    gap = float(kr_o[n0]) / float(kr_c[d]) - 1
        out.append({"date": str(d), "drift": round(drift * 100, 3),
                    "next_gap": round(gap * 100, 3) if gap is not None else None,
                    "next_close": round(nxt_close * 100, 3) if nxt_close is not None else None})
    return out


def build(w: pd.DataFrame, ticks: pd.DataFrame, full: bool,
          refs: pd.DataFrame | None = None) -> dict:
    d: dict = {
        "updated": time.time(), "leverage": A.LEVERAGE, "full_res": full,
        "n_slots": int(len(w)), "t": [], "basis": {}, "labels": BASIS_LABEL,
        "regime": [], "origin_spans": [], "costs": [], "latest": {},
        "stats": {}, "beta": {}, "notional_tiers": A.NOTIONAL_TIERS,
    }
    if w.empty:
        return d

    d["t"] = [int(x.timestamp()) for x in w.index]
    for k in BASIS_KEYS:
        col = f"basis_{k}"
        if col in w.columns:
            d["basis"][k] = clean(w[col], 2)
    for col, key, nd in PX_COLS:
        if col in w.columns:
            d[key] = clean(w[col], nd)
    if "regime" in w.columns:
        d["regime"] = [str(x) for x in w["regime"]]
    d["origin_spans"] = origin_spans(w)
    d["costs"] = _cost_rows(w)
    d["beta"] = A.regress_beta(w, regime="both")
    d["beta_long"] = _BETA_LONG        # 页面结论横幅固定用这个，不随范围翻转

    # latest 的键必须与数组的键一致（短键），不能用 DataFrame 的列名——
    # 否则页面按短键取值全是 undefined，卡片显示成一片"—"。
    last = w.iloc[-1]
    latest = {"ts": int(w.index[-1].timestamp())}
    pairs = ([(f"basis_{k}", f"basis_{k}") for k in BASIS_KEYS]
             + [(col, key) for col, key, _n in PX_COLS]
             + [("regime", "regime")])
    for col, key in pairs:
        if col in w.columns and pd.notna(last.get(col)):
            v = last[col]
            latest[key] = str(v) if isinstance(v, str) else round(float(v), 6)
    d["latest"] = latest

    # 统计只用"双开且两腿都有新鲜观测"：其余时段总有一条腿是冻结的 ffill 值，
    # 港股公众假期还会伪装成 both（FX 是 24h 源，照样产行）
    both = w[A.both_live_mask(w)]
    stats = {}
    for k in BASIS_KEYS:
        col = f"basis_{k}"
        if col in both.columns:
            s = both[col].dropna()
            if len(s) >= 2:
                stats[k] = {"label": BASIS_LABEL[k][0], "n": int(len(s)),
                            "mean": round(float(s.mean()), 1),
                            "std": round(float(s.std()), 1),
                            "p5": round(float(s.quantile(.05)), 1),
                            "p50": round(float(s.median()), 1),
                            "p95": round(float(s.quantile(.95)), 1),
                            "absmax": round(float(s.abs().max()), 1)}
    d["stats"] = stats

    # 按时段分组：hk_solo（裸奔段）是本项目最重要的观测对象
    if "regime" in w.columns and "basis_K_krw" in w.columns:
        by = {}
        for g, sub in w.groupby("regime"):
            s = sub["basis_K_krw"].dropna()
            if len(s) >= 2:
                by[str(g)] = {"n": int(len(s)), "mean": round(float(s.mean()), 1),
                              "std": round(float(s.std()), 1),
                              "absmax": round(float(s.abs().max()), 1)}
        d["by_regime"] = by

    if refs is not None and not refs.empty:
        d["solo_scatter"] = solo_scatter(refs)

    if len(ticks):
        d["ticks"] = {"n": int(len(ticks))}
    return d


def write(obj: dict, name: str) -> int:
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = os.path.join(OUT_DIR, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"),
                  allow_nan=False)
    dst = os.path.join(OUT_DIR, name)
    os.replace(tmp, dst)          # 原子替换，页面不会读到半个文件
    return os.path.getsize(dst)


def _prepare(since: str | None, interval: str):
    w, ticks, refs = A.load(A.DB_PATH, since, interval)
    if w.empty:
        return w, ticks, refs
    w = A.derive(w, refs)
    w = w[A.tradeable_mask(w)]
    return w, ticks, refs


def run_long() -> str:
    global _BETA_LONG
    since = (pd.Timestamp.now("UTC") - pd.Timedelta(days=LONG_D)).strftime("%Y-%m-%d")
    w, ticks, refs = _prepare(since, "1m")
    if w.empty:
        return "long: no data"
    lw = w.resample(LONG_RULE).last().dropna(how="all")
    _BETA_LONG = A.regress_beta(lw, regime="both")
    _BETA_LONG["window_days"] = LONG_D
    _BETA_LONG["min_days_for_fx"] = A.MIN_DAYS_FOR_FX
    n = write(build(lw, ticks, False, refs), "data_long.json")
    return f"data_long {len(lw)}pt/{n // 1024}KB"


def run_recent() -> str:
    since = (pd.Timestamp.now("UTC")
             - pd.Timedelta(hours=RECENT_H + LOAD_PAD_H)).strftime("%Y-%m-%d %H:%M:%S")
    w, ticks, refs = _prepare(since, "1m")
    if w.empty:
        return "recent: no data"
    cut = w.index.max() - pd.Timedelta(hours=RECENT_H)
    recent = w[w.index >= cut]
    if not len(recent):
        recent = w
    n = write(build(recent, ticks, True, refs), "data.json")
    return f"data {len(recent)}pt/{n // 1024}KB"


def run_once() -> str:
    # 必须先跑 long：短窗口要复用它算出的 β
    return run_long() + "  |  " + run_recent()


def main() -> None:
    daemon = "--daemon" in sys.argv
    every = 10
    for a in sys.argv:
        if a.startswith("--every="):
            every = int(a.split("=")[1])
    if not daemon:
        print(run_once())
        return
    print(f"exporter daemon started, every={every}s -> {OUT_DIR}", flush=True)
    last_long = 0.0
    while True:
        t0 = time.time()
        try:
            if t0 - last_long >= 300:      # 长周期文件 5 分钟一次即可
                msg = run_long()
                last_long = t0
            else:
                msg = run_recent()
        except Exception as e:
            msg = f"ERROR {type(e).__name__}: {str(e)[:160]}"
        print(f"{time.strftime('%H:%M:%S', time.gmtime())}Z {msg} "
              f"({time.time() - t0:.1f}s)", flush=True)
        time.sleep(max(1.0, every - (time.time() - t0)))


if __name__ == "__main__":
    main()
