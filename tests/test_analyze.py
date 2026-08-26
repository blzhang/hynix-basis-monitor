import numpy as np
import pandas as pd
import pytest

from collector import analyze as A

HKT = "Asia/Hong_Kong"


# ------------------------------------------------------------- 纯口径函数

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


# ------------------------------------------------------------------- 回归

def test_regress_beta_完美2倍杠杆无汇率敞口():
    rng = np.random.default_rng(0)
    r_krw = rng.normal(0, 0.01, 400)
    r_fx = rng.normal(0, 0.003, 400)
    w = pd.DataFrame({"r_7709_K": 2 * r_krw, "r_hynix_krw_K": r_krw, "r_fx": r_fx})
    out = A.regress_beta(w)
    assert out["beta1"] == pytest.approx(2.0, abs=0.02)
    assert out["beta2"] == pytest.approx(0.0, abs=0.05)
    assert out["r2"] > 0.99


def test_regress_beta_裸汇率敞口():
    rng = np.random.default_rng(1)
    r_krw = rng.normal(0, 0.01, 400)
    r_fx = rng.normal(0, 0.003, 400)
    w = pd.DataFrame({"r_7709_K": 2 * r_krw + 2 * r_fx,
                      "r_hynix_krw_K": r_krw, "r_fx": r_fx})
    out = A.regress_beta(w)
    assert out["beta2"] == pytest.approx(2.0, abs=0.05)


def test_regress_beta_样本不足返回None():
    w = pd.DataFrame({"r_7709_K": [0.1], "r_hynix_krw_K": [0.05], "r_fx": [0.0]})
    assert A.regress_beta(w)["beta1"] is None


# --------------------------------------------------------------- 盘口深度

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


def test_depth_executable_空盘口():
    d = A.depth_executable([], notional_hkd=100_000)
    assert d["filled_hkd"] == 0.0 and d["vwap"] is None


# ----------------------------------------------------- 韩国日锚点与时段标签

def _idx(*times):
    return pd.DatetimeIndex([pd.Timestamp(t, tz=HKT) for t in times])


def test_韩国锚日_1430之前用前一交易日():
    idx = _idx("2026-08-26 10:00", "2026-08-26 14:29")
    got = A.korea_anchor_date(idx, available=["2026-08-24", "2026-08-25", "2026-08-26"])
    assert list(got) == ["2026-08-25", "2026-08-25"]


def test_韩国锚日_1430之后滚到当天():
    """14:30 HKT 韩国已收盘，新的韩国交易日开始，锚点滚到今天的收盘。

    结果是裸奔段的 basis 恰好等于 7709 自 14:30 起的漂移
    （因为此时正股价格恒等于其当日收盘，r_hynix ≡ 0）——
    这个时段的语义由口径定义自然导出，不需要特判。
    """
    idx = _idx("2026-08-26 14:30", "2026-08-26 15:59")
    got = A.korea_anchor_date(idx, available=["2026-08-24", "2026-08-25", "2026-08-26"])
    assert list(got) == ["2026-08-26", "2026-08-26"]


def test_韩国锚日_跳过缺失日():
    # 2026-08-25 无锚点（韩国假日），须回退到 08-24
    idx = _idx("2026-08-26 10:00")
    got = A.korea_anchor_date(idx, available=["2026-08-24", "2026-08-26"])
    assert list(got) == ["2026-08-24"]


def test_韩国锚日_无可用日返回None():
    idx = _idx("2026-08-26 10:00")
    got = A.korea_anchor_date(idx, available=["2026-08-26"])
    assert got[0] is None


def test_regime标签():
    idx = _idx("2026-08-26 08:30", "2026-08-26 10:00", "2026-08-26 12:30",
               "2026-08-26 13:30", "2026-08-26 15:00", "2026-08-26 20:00")
    got = list(A.regime_of(idx))
    assert got == ["pre_hk", "both", "hk_lunch", "both", "hk_solo", "closed"]


# ------------------------------------------------------------- 陈旧度推导

def test_stale_seconds_价格不变时累积():
    """Naver 的 localTradedAt 是响应生成时刻不是成交时刻，age_sec 量的是
    网络延迟不是报价陈旧度。真正的陈旧度只能从我们自己的序列推。"""
    idx = _idx("2026-08-26 10:00:00", "2026-08-26 10:00:10",
               "2026-08-26 10:00:20", "2026-08-26 10:00:30")
    s = pd.Series([100.0, 100.0, 100.0, 101.0], index=idx)
    got = A.stale_seconds(s)
    assert list(got) == [0.0, 10.0, 20.0, 0.0]


def test_负age被clip到0():
    s = pd.Series([-0.3, 5.0, -1.0])
    assert list(A.clip_age(s)) == [0.0, 5.0, 0.0]


def test_锚点缺口护栏():
    """Yahoo 日线实测会缺根。缺口下宁可给 None 也不给错值。"""
    idx = _idx("2026-08-26 10:00")
    # 最近可用锚点是 08-25，间隔 1 天，正常
    assert A.korea_anchor_date(idx, available=["2026-08-25"])[0] == "2026-08-25"
    # 隔了一个月，必然是数据缺口
    assert A.korea_anchor_date(idx, available=["2026-07-20"])[0] is None
    # 周末 + 假期边界：5 天内仍接受
    assert A.korea_anchor_date(idx, available=["2026-08-21"])[0] == "2026-08-21"
    assert A.korea_anchor_date(idx, available=["2026-08-20"])[0] is None


def test_tradeable_mask剔除双市场休市():
    idx = _idx("2026-08-26 10:00", "2026-08-26 22:00")
    w = pd.DataFrame({"regime": A.regime_of(idx)}, index=idx)
    assert list(A.tradeable_mask(w)) == [True, False]


def test_at_time_of_day取锚定时刻而非当日最后():
    """FX 是 24h 市场，取'当日最后一个'会与 14:30 的锚点差 9.5 小时。"""
    idx = _idx("2026-08-25 10:00", "2026-08-25 14:30", "2026-08-25 23:50")
    s = pd.Series([1.0, 2.0, 3.0], index=idx)
    got = A._at_time_of_day(s, A.KRX_CLOSE_MIN)
    assert got["2026-08-25"] == 2.0        # 不是 3.0


def test_regress_beta_给出标准误():
    """只报点估计会让结论随时间范围翻转：实测 8h 窗口 β₂=0.50、
    14d 窗口 β₂=0.003，差别全在 r_fx 的变异量上。必须报标准误。"""
    rng = np.random.default_rng(7)
    r_krw = rng.normal(0, 0.01, 500)
    r_fx = rng.normal(0, 0.003, 500)
    noise = rng.normal(0, 0.0005, 500)
    w = pd.DataFrame({"r_7709_K": 2 * r_krw + noise,
                      "r_hynix_krw_K": r_krw, "r_fx": r_fx})
    out = A.regress_beta(w, regime=None)
    assert out["se_beta1"] is not None and out["se_beta1"] > 0
    assert out["se_beta2"] is not None and out["se_beta2"] > 0
    # 真值 β₂=0 应落在 2σ 内
    assert abs(out["beta2"]) < 2 * out["se_beta2"]


def test_r_fx几乎不动时beta2标准误很大():
    """识别不出来就要在标准误上体现出来，而不是给一个自信的错数。"""
    rng = np.random.default_rng(8)
    r_krw = rng.normal(0, 0.01, 300)
    tiny_fx = rng.normal(0, 1e-6, 300)          # 汇率几乎不动
    w = pd.DataFrame({"r_7709_K": 2 * r_krw + rng.normal(0, 5e-4, 300),
                      "r_hynix_krw_K": r_krw, "r_fx": tiny_fx})
    out = A.regress_beta(w, regime=None)
    assert out["se_beta2"] > 10 * out["se_beta1"]


def test_load_live_age表稀疏时不崩(tmp_path):
    """pivot_table 丢掉 age_sec 全 NULL 的行 → age 与 wide 行数不等。

    富途盘口三源没有 source_ts 却是每轮必采的，Naver 有 source_ts 但
    韩国休市时降频到 1/6。生产环境实测报
    ValueError: Length mismatch: Expected axis has 2 elements, new values have 11。
    """
    import time
    from collector import store

    db = str(tmp_path / "live.db")
    conn = store.connect(db)
    store.init_db(conn)

    class R:
        def __init__(self, source, value, ccy, source_ts=None):
            self.source, self.value, self.ccy = source, value, ccy
            self.source_ts, self.meta, self.error = source_ts, {}, None

    base = int(time.time()) // 10 * 10 - 600
    for i in range(12):
        slot = base + i * 10
        rows = [R("futu_7709_bid", 38.44, "HKD_PER_SHARE"),      # 无 source_ts
                R("futu_7709_ask", 38.46, "HKD_PER_SHARE"),
                R("futu_7709_prev_close", 37.24, "HKD_PER_SHARE")]
        if i % 6 == 0:                                            # 有 source_ts，稀疏
            rows.append(R("naver_hynix_last", 1_700_000.0, "KRW_PER_SHARE",
                          source_ts=slot - 1))
        store.write_readings(conn, slot, rows)
    conn.close()

    w, ticks = A.load_live(db)          # 修复前这里抛 ValueError
    assert len(w) == 12
    assert w["mid_7709"].notna().all()
    assert "hynix_age_raw" in w.columns
    assert w["hynix_age_raw"].notna().sum() == 2      # 只有 i=0,6 两格有
