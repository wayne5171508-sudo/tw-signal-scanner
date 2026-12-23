"""loss_review.py:虧損原因歸類不偷看進場後的資料,樣本不夠不下結論。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import loss_review as R  # noqa: E402

BARS = [["09:00", 100, 102, 99, 100, 1], ["09:05", 100, 102, 99, 100, 1], ["09:10", 100, 102, 99, 100, 1],
        ["09:15", 100, 101.5, 99.9, 101, 1], ["09:20", 101, 101, 95, 96, 1]]


def _t(**k):
    return {"code": "1", "t": "09:15", "side": -1, "entry": 100, "stop": 101, "target": 97, "exit": 101, "exit_t": "09:15", "why": "停損", "net": -1300, **k}


def test_causes():
    assert R.causes(_t(), BARS, [["09:10", 40], ["09:16", -90]]) == ["tight", "against", "shake"]       # 09:16 的大盤分數進場時還不知道
    assert R.causes(_t(stop=104, exit=104), BARS, []) == ["shake"]
    assert R.causes(_t(t="09:05"), BARS[:4], []) == ["early"]                                           # K 棒不夠就不判斷停損遠近
    assert R.causes(_t(exit=99.9, why="停利", net=-100), BARS, []) == ["tight", "cost"]


def test_review_needs_enough_samples_and_real_difference():
    day = lambda i, early, net: {"date": f"d{i:02d}", "net": net, "trades": [_t(t="09:05" if early else "10:00", net=net, target=None)]}
    load = lambda d: ({}, [])
    state = lambda days: R.review({"days": days}, load)["total"][0]["state"]
    assert state([day(i, i % 2, -500 if i % 2 else 100) for i in range(40)]) == "樣本太少"
    assert state([day(i, i % 2, -500 if i % 2 else 100) for i in range(60)]) == "待驗證"
    assert state([day(i, i % 2, 100 if i % 2 else -500) for i in range(60)]) == "看不出影響"
    r = R.review({"days": [day(1, False, -500), day(2, True, 300)]}, load)
    assert r["days"] == {"d01": {"net": -500, "lost": 1, "why": {"wrong": 1}}}                           # 只檢討虧損日
