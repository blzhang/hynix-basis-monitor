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
    往返 = (kr_side_cost(n, "buy", KRFees(platform_fee=0.0))
            + kr_side_cost(n, "sell", KRFees(platform_fee=0.0)))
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
