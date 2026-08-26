import json
import os

import pandas as pd
import pytest

from collector import export_web as E

HKT = "Asia/Hong_Kong"


def _w(n=5, **extra):
    idx = pd.date_range("2026-08-26 09:30", periods=n, freq="10s", tz=HKT)
    base = {
        "basis_K_krw": [1.0, 2.0, 3.0, 4.0, 5.0][:n],
        "basis_K_hkd": [1.1, 2.1, 3.1, 4.1, 5.1][:n],
        "basis_O_krw": [0.9, 1.9, 2.9, 3.9, 4.9][:n],
        "basis_O_hkd": [1.2, 2.2, 3.2, 4.2, 5.2][:n],
        "mid_7709": [38.45] * n,
        "hynix_krw": [1_700_000.0] * n,
        "spread_7709_bps": [5.2] * n,
        "regime": ["both"] * n,
        "origin": ["live"] * n,
    }
    base.update(extra)
    return pd.DataFrame(base, index=idx)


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
    d = E.build(_w(), pd.DataFrame(), full=True)
    assert len(d["t"]) == 5
    assert set(d["basis"]) == {"K_krw", "K_hkd", "O_krw", "O_hkd"}
    assert d["basis"]["K_krw"] == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert d["full_res"] is True
    assert d["n_slots"] == 5


def test_build输出的json可序列化():
    w = _w(3, basis_K_krw=[1.0, float("nan"), 3.0])
    d = E.build(w, pd.DataFrame(), full=True)
    s = json.dumps(d)          # NaN 若没清干净这里会产出非法 JSON
    assert "NaN" not in s and "Infinity" not in s
    json.loads(s)              # 必须能被浏览器的 JSON.parse 等价解析


def test_build带出成本档位():
    d = E.build(_w(), pd.DataFrame(), full=True)
    assert len(d["costs"]) == len(E.A.NOTIONAL_TIERS)
    row = d["costs"][0]
    assert {"notional", "single_bps", "two_leg_bps"} <= set(row)
    assert row["single_bps"] > 0
    # 双腿必须远贵于单腿——韩国 0.2% 卖出税经 2x 名义放大
    assert row["two_leg_bps"] > row["single_bps"] * 3


def test_build标注回补区间():
    """回补段与自采段分辨率、价格类型都不同，页面必须能区分。"""
    idx = pd.date_range("2026-08-26 09:30", periods=4, freq="1min", tz=HKT)
    w = pd.DataFrame({"basis_K_krw": [1.0, 2.0, 3.0, 4.0],
                      "mid_7709": [38.4] * 4,
                      "regime": ["both"] * 4,
                      "origin": ["yahoo", "yahoo", "live", "live"]}, index=idx)
    d = E.build(w, pd.DataFrame(), full=True)
    spans = d["origin_spans"]
    assert [s["origin"] for s in spans] == ["yahoo", "live"]
    assert spans[0]["from"] == int(idx[0].timestamp())
    assert spans[0]["to"] == int(idx[1].timestamp())
    assert spans[1]["from"] == int(idx[2].timestamp())


def test_build输出regime供页面画底纹():
    w = _w(3, regime=["both", "hk_solo", "hk_solo"])
    d = E.build(w, pd.DataFrame(), full=True)
    assert d["regime"] == ["both", "hk_solo", "hk_solo"]


def test_build无数据不炸():
    d = E.build(pd.DataFrame(), pd.DataFrame(), full=True)
    assert d["n_slots"] == 0 and d["t"] == []


def test_build_latest给出最新一点():
    d = E.build(_w(), pd.DataFrame(), full=True)
    assert d["latest"]["basis_K_krw"] == 5.0
    assert d["latest"]["mid_7709"] == 38.45


def test_短窗口加载宽度足够算出锚点():
    """锚点汇率取锚定日 14:30 HKT 那一刻的值。若只加载导出窗口本身，
    锚定日不在窗内，ref_fx_K 全 NaN，β 回归拿不到任何样本。"""
    assert E.LOAD_PAD_H >= 72       # 至少覆盖周末
