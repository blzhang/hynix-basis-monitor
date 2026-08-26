"""解析层测试。全部走离线 fixture，绝不联网。"""
import json
import os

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
    # "1,694,500" 直接 float() 会炸，这是最容易踩的坑
    rs = S.parse_naver(load("naver_000660.json"))
    last = next(r for r in rs if r.source == "naver_hynix_last")
    assert isinstance(last.value, float)


def test_parse_naver_昨收方向正确():
    """上涨时 prev = last - chg，下跌时 prev = last + chg。搞反了 basis 直接翻号。"""
    payload = {"datas": [{
        "closePrice": "1,694,500", "compareToPreviousClosePrice": "16,500",
        "compareToPreviousPrice": {"code": "2"}, "marketStatus": "OPEN",
        "localTradedAt": "2026-08-26T15:08:51+09:00"}]}
    rs = S.parse_naver(payload)
    assert next(r for r in rs if r.source == "naver_hynix_prev_close").value == 1_678_000

    payload["datas"][0]["compareToPreviousPrice"] = {"code": "5"}     # 하락
    rs = S.parse_naver(payload)
    assert next(r for r in rs if r.source == "naver_hynix_prev_close").value == 1_711_000

    payload["datas"][0]["compareToPreviousPrice"] = {"code": "3"}     # 보합
    payload["datas"][0]["compareToPreviousClosePrice"] = "0"
    rs = S.parse_naver(payload)
    assert next(r for r in rs if r.source == "naver_hynix_prev_close").value == 1_694_500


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


def test_parse_yahoo_quote_坏数据记error不抛():
    rs = S.parse_yahoo_quote({"chart": {"result": []}}, "fx_usdkrw", S.KRW_USD)
    assert rs[0].error and rs[0].value is None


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


def test_parse_yahoo_bars能被store直接吃下():
    import tempfile
    from collector import store
    rows = S.parse_yahoo_bars(load("yahoo_chart_7709.json"), "7709.HK", "1m")
    conn = store.connect(os.path.join(tempfile.mkdtemp(), "t.db"))
    store.init_db(conn)
    assert store.upsert_bars(conn, rows) == len(rows)
    conn.close()


def test_parse_frankfurter():
    rs = S.parse_frankfurter(load("frankfurter_usdhkd.json"))
    assert 7.0 < rs[0].value < 8.5         # 联汇制区间
    assert rs[0].ccy == S.HKD_USD
    assert rs[0].meta["frequency"] == "daily"


def test_reading_默认值():
    r = S.Reading(source="x")
    assert r.value is None and r.meta == {} and r.error is None


def test_num剥逗号():
    assert S._num("1,694,500") == 1_694_500.0
    assert S._num(38.46) == 38.46
    assert S._num("0") == 0.0
