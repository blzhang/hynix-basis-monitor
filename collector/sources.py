"""数据源适配层。

铁律：本层只取原始值，不做任何单位换算。
raw value / ccy / source_ts 原样入库，口径换算全部留给分析层——
日基准、汇率源、杠杆倍数这些参数一定会被反复调整，
调一次就要重采数据的设计不可接受。

解析（parse_*）与抓取（fetch_*）分离，让解析逻辑离线可测。
所有网络调用强制超时（见 ~/.claude/CLAUDE.md 全局约定）。

已验证的负面结论：**富途 OpenAPI 不提供韩股行情**。
富途 2026-07 已上线韩股直连交易，但 futu-api 10.10.7008 的 Market 枚举
仍只有 HK/US/SH/SZ/JP/SG/AU/MY/CA/FX/CC/EC，get_global_state() 也没有
market_kr。正股只能走 Naver——这是本项目最大的架构约束，
也意味着基差的两条腿来自两个互不相干的时间戳域。
"""
from __future__ import annotations

import datetime as dt
import json
import urllib.request
from dataclasses import dataclass, field
from typing import Any

HTTP_TIMEOUT = 12
UA = "Mozilla/5.0 (X11; Linux x86_64)"

CODE_7709 = "HK.07709"      # 富途代码
SYM_7709 = "7709.HK"        # Yahoo 代码
SYM_HYNIX = "000660.KS"     # Yahoo 代码
SYM_USDKRW = "USDKRW=X"     # Yahoo 代码
SYM_USDHKD = "USDHKD=X"     # Yahoo 代码，仅回补用（实时走 frankfurter）
NAVER_HYNIX = "000660"      # Naver 代码

# 单位标签
KRW_SHARE = "KRW_PER_SHARE"
HKD_SHARE = "HKD_PER_SHARE"
KRW_USD = "KRW_PER_USD"
HKD_USD = "HKD_PER_USD"

# Naver 涨跌方向 code：1=상한 2=상승 3=보합 4=하한 5=하락
_RISING = {"1", "2"}
_FALLING = {"4", "5"}
_FLAT = {"3"}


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
    """Naver 的数字带千分位逗号，'1,694,500' 直接 float() 会炸。"""
    if isinstance(x, (int, float)):
        return float(x)
    return float(str(x).replace(",", "").strip())


# ---------------------------------------------------------------- Naver

def parse_naver(payload: dict) -> list[Reading]:
    """SK 海力士现价 + 昨收 + 市场状态。

    昨收单独作为一条 Reading，因为它是日收益率的分母，
    必须与现价同源同时刻取，不能事后从别处拼。

    Naver 只给"涨跌额 + 方向"，昨收要反推。方向搞反 basis 直接翻号，
    所以方向码单独测（见 test_parse_naver_昨收方向正确）。
    """
    try:
        datas = payload.get("datas") or []
        if not datas:
            return [Reading(source="naver_hynix_last", error="empty_datas")]
        d = datas[0]
        last = _num(d["closePrice"])            # Naver 的 closePrice 即现价
        chg = abs(_num(d["compareToPreviousClosePrice"]))
        code = str((d.get("compareToPreviousPrice") or {}).get("code", ""))
        if code in _RISING:
            prev = last - chg
        elif code in _FALLING:
            prev = last + chg
        elif code in _FLAT:
            prev = last                          # 보합（持平）
        else:
            # Naver 改码表就会走到这里。不能默默当持平：那样 prev=last、
            # r_hynix 恒为 0，basis 直接等于 r_7709，而 error 是 None，
            # 页面上一点提示都没有。宁可整条读数报错。
            return [Reading(source="naver_hynix_last",
                            error=f"unknown_direction_code:{code!r}"),
                    Reading(source="naver_hynix_prev_close",
                            error=f"unknown_direction_code:{code!r}")]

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
        rs = parse_yahoo_quote(fetch_yahoo_chart(SYM_USDKRW, "1m", "1d"),
                               "fx_usdkrw", KRW_USD)
        if rs and rs[0].error is None:
            return rs
    except Exception:
        pass
    try:
        d = _get_json("https://api.stock.naver.com/marketindex/exchange/FX_USDKRW")
        return [Reading(source="fx_usdkrw", value=_num(d["closePrice"]), ccy=KRW_USD,
                        source_ts=None, meta={"fallback": "naver_hana"})]
    except Exception as e:
        return [_err("fx_usdkrw", e)]


# ----------------------------------------------------------- frankfurter

def parse_frankfurter(payload: dict) -> list[Reading]:
    try:
        return [Reading(source="fx_usdhkd", value=float(payload["rates"]["HKD"]),
                        ccy=HKD_USD, source_ts=None,
                        meta={"date": payload.get("date"), "frequency": "daily"})]
    except Exception as e:
        return [_err("fx_usdhkd", e)]


def fetch_usdhkd() -> list[Reading]:
    """USD/HKD。联系汇率制，日频源足够；meta.date 记录报价日期用于判断新鲜度。"""
    try:
        return parse_frankfurter(
            _get_json("https://api.frankfurter.app/latest?from=USD&to=HKD"))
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
        for name, levels in (("bid", bids), ("ask", asks)):
            lvl = levels[0]
            out.append(Reading(
                source=f"futu_7709_{name}", value=float(lvl[0]), ccy=HKD_SHARE,
                source_ts=None,
                meta={"volume": float(lvl[1]), "order_count": int(lvl[2]),
                      "depth5": [[float(x[0]), float(x[1])] for x in levels[:5]],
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
    """港股市场状态，供分析层区分盘中/休市。"""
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
