import calendar
import time

from collector import collect, sources as S


def test_slot为10秒():
    assert collect.SLOT_SEC == 10
    assert collect.ROUND_BUDGET < collect.SLOT_SEC   # 单轮预算必须小于周期


def test_韩国开市时naver每轮都采():
    for rnd in range(6):
        assert S.fetch_naver_hynix in collect.due_fetchers(rnd, korea_open=True)


def test_韩国休市时naver降到60秒():
    hit = [r for r in range(12)
           if S.fetch_naver_hynix in collect.due_fetchers(r, korea_open=False)]
    assert hit == [0, 6]        # every 6 轮 = 60 秒


def test_汇率60秒一次():
    hit = [r for r in range(12)
           if S.fetch_usdkrw in collect.due_fetchers(r, korea_open=True)]
    assert hit == [0, 6]


def test_usdhkd_15分钟一次():
    hit = [r for r in range(271)
           if S.fetch_usdhkd in collect.due_fetchers(r, korea_open=True)]
    assert hit == [0, 90, 180, 270]     # every 90 轮 = 900 秒


def test_轮次由slot推导而非内部计数器():
    # 服务重启后节奏不能乱，同一个 rnd 必须给出同一组源
    assert collect.due_fetchers(7, True) == collect.due_fetchers(7, True)


def _kst(y, m, d, hh, mm) -> float:
    """构造一个 KST 时刻对应的 unix 秒。"""
    return calendar.timegm((y, m, d, hh - 9, mm, 0, 0, 0, 0))


def test_korea_is_open_盘中():
    assert collect.korea_is_open(_kst(2026, 8, 26, 9, 0))     # 开盘瞬间
    assert collect.korea_is_open(_kst(2026, 8, 26, 12, 30))   # KRX 无午休
    assert collect.korea_is_open(_kst(2026, 8, 26, 15, 29))


def test_korea_is_open_收盘与盘前():
    assert not collect.korea_is_open(_kst(2026, 8, 26, 15, 30))   # 收盘瞬间即闭
    assert not collect.korea_is_open(_kst(2026, 8, 26, 8, 59))
    assert not collect.korea_is_open(_kst(2026, 8, 26, 20, 0))


def test_korea_is_open_周末():
    # 2026-08-29 是周六，2026-08-30 是周日
    assert not collect.korea_is_open(_kst(2026, 8, 29, 11, 0))
    assert not collect.korea_is_open(_kst(2026, 8, 30, 11, 0))


def test_summarize不因缺数据崩溃():
    assert "ok=0" in collect.summarize([])
    rs = [S.Reading(source="futu_7709_bid", value=38.44, ccy=S.HKD_SHARE),
          S.Reading(source="futu_7709_ask", value=38.46, ccy=S.HKD_SHARE),
          S.Reading(source="naver_hynix_last", value=1_694_500.0),
          S.Reading(source="naver_hynix_prev_close", value=1_678_000.0),
          S.Reading(source="fx_usdkrw", error="boom")]
    s = collect.summarize(rs)
    assert "7709=38.450" in s and "sp=5.2bps" in s
    assert "hynix=1,694,500" in s and "+0.98%" in s
    assert "fx_usdkrw" in s
