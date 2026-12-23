"""research/swing.py 的流程:沒有訊號的假行情超額接近 0、成本手算相符、除權息不算虧、下市扣一成、沒偷看換股日之後。"""
import os, sys
import pytest
np = pytest.importorskip("numpy"); pd = pytest.importorskip("pandas")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research"))
import study, swing  # noqa: E402


def world(n=60, days=500, seed=0, vol=.02):
    rng = np.random.default_rng(seed); idx = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2015-01-01", periods=days)]
    cols = [str(1101 + i) for i in range(n)]
    c = pd.DataFrame(50 * np.exp(np.cumsum(rng.normal(0, vol, (days, n)), 0)), idx, cols)
    o = c.shift(1).fillna(50.); return {"o": o, "c": c, "chg": c - o, "val": c * 0 + 2e8}


def prep(W, ex=None):
    return swing.prep(W, pd.DataFrame(ex or {}), pd.DataFrame(False, W["c"].index, W["c"].columns))


def test_no_signal_no_excess_and_no_lookahead():
    W = world(); P = prep(W)
    res, rd, pool, _, _ = swing.suite(P, {}, "2015-09-01", "2016-11-30")
    assert {r['rule'] for r in res} >= {'sue_rev', 'volmom'}
    d = list(P['c'].index); fake = {x: {c: 1. for c in P['c'].columns} for x in d}
    tr = swing.trust11(P, fake, '2015-09-01', '2016-11-30', None); assert tr['avg_n'] == 5 and tr['net_ann'] < tr['gross_ann']
    assert abs(np.mean(rd)) < 3 * np.std(rd) / len(rd) ** .5 + .05
    R = swing.rebal_days(list(P["c"].index))[12]; i = list(P["c"].index).index(R)
    a = swing.rank_signals(P, {}, R, i)[0]["mom"]
    W2 = {k: v.copy() for k, v in W.items()}; W2["c"].iloc[i:] *= 3; W2["o"].iloc[i:] *= 3
    pd.testing.assert_series_equal(a, swing.rank_signals(prep(W2), {}, R, i)[0]["mom"])


def test_cost_dividend_and_delist():
    W = world(3, 120, vol=0.); W["c"][:] = 50.; W["o"][:] = 50.; W["chg"][:] = 0.
    d = list(W["c"].index); reb = swing.rebal_days(d)[:2]; x = d[d.index(reb[0]) + 3]
    one = lambda code, P: swing.run(P, {}, None, "2015-01-01", "2015-12-31", lambda R, i: [code], reb=reb)[0].iloc[0]
    want = (1 - swing.FEE) / (1 + .1 / 50) * (1 - swing.FEE - swing.TAX) * (1 - .1 / 50) - 1
    assert one("1101", prep(W)) == pytest.approx(want)
    for k in ("c", "o"): W[k].loc[x:, "1102"] = 45.           # 除息 5 元:參考價 45,不能算虧
    W["chg"].loc[x, "1102"] = np.nan
    assert one("1102", prep(W, {"1102": {x: 45.}})) > -.01
    for k in ("c", "o", "chg"): W[k].loc[x:, "1103"] = np.nan  # 從此沒交易
    assert one("1103", prep(W)) < -.1


def test_limit_seven_percent_before_june_2015():
    ref = pd.DataFrame({"1111": [100., 100.]}, index=["2015-05-29", "2015-06-01"])
    assert list(swing.lim(ref, True)["1111"]) == [107., 110.]
    assert list(swing.lim(ref, False)["1111"]) == [93., 90.]
