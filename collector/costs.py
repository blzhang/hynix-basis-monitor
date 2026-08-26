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
    """港股（7709.HK 为 ETP，免印花税）。

    免印花税已由 HKEX《List of Securities》独立核对：7709/3030/2800 的
    "Subject to Stamp Duty" 列为空，00700 为 Y。单边省 10bps，对本策略是决定性的。
    """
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


# 阶梯式平台使用费：(每月累计单数上界, 每笔港元)，上界 None 表示无上限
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
                             fees: HKFees = HKFees(),
                             platform_fee: float | None = None,
                             taker: bool = True) -> float:
    """只交易 7709、赌 basis 均值回复的往返成本（bps）。

    这是默认口径：双腿跨市场套利在富途费率下基本不可行
    （见 two_leg_roundtrip_bps，约 99bps vs 单腿 14bps）。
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
    所以对冲腿的名义是 N*leverage。韩国 0.2% 卖出税因此被放大 leverage 倍——
    单这一项就是 40bps，是双腿口径不可行的主因。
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
