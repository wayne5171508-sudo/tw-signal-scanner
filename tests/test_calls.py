"""「我看好這檔」的結算(index.html)要和名單成績(market.py)同一套算法;名單和大盤比較、K 棒存檔。"""
import gzip
import json
import os
import random
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import market  # noqa: E402
import team  # noqa: E402


def _times():
    return [f"{9 + m // 60:02d}:{m % 60:02d}" for m in range(0, 270, 5)]


def _js(cases):
    src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    pick = lambda head: next(x for x in src.splitlines() if x.startswith(head))
    a, b = src.index("function settleCall("), src.index("async function getGz(")
    js = "\n".join([pick("const hmMin ="), pick("const tickOf ="), pick("const callBar ="), src[a:b],
                    "const C = JSON.parse(require('fs').readFileSync(0));console.log(JSON.stringify(C.map(([c, b]) => settleCall(c, b, .23))))"])
    return json.loads(subprocess.run(["node", "-e", js], input=json.dumps(cases), capture_output=True, text=True, check=True).stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_settle_matches_market_plan_exit():
    rnd, cases, want = random.Random(7), [], []
    for i in range(300):
        side, px, bars = rnd.choice((1, -1)), rnd.choice((12.3, 48, 97.5, 133, 325, 880)), []
        for t in _times():
            code = "2455"
            o = team.to_tick(px, code)
            c = team.to_tick(px * (1 + rnd.gauss(0, .004)), code)
            h, l = team.to_tick(max(o, c) * (1 + abs(rnd.gauss(0, .002))), code), team.to_tick(min(o, c) * (1 - abs(rnd.gauss(0, .002))), code)
            bars.append([t, o, h, l, c])
            px = c
        stop, tgt = rnd.choice((.8, 1.3, 2.5)), rnd.choice((None, 1.1, 3.0))
        cases.append([{"code": "2455", "side": side, "at": "10:02", "stop": stop, "target": tgt, "pc": None}, bars])
        first = next(b for b in bars if b[0] >= "10:05")                              # 按下後的下一根
        e, near, far = first[1], (team.tick_ceil if side > 0 else team.tick_floor), (team.tick_floor if side > 0 else team.tick_ceil)
        fs = {"price": e, "side": side, "t": "10:05", "plan": {"stop": near(e * (1 - side * stop / 100), "2455"), "target": far(e * (1 + side * tgt / 100), "2455") if tgt else None}}
        pe = market.plan_exit(fs, [dict(zip("tohlc", b)) for b in bars])
        want.append((pe["exit"], pe["price"], market.slip_net("2455", {"first": fs, "plan_exit": pe})))
    got = _js(cases)
    assert {w[0] for w in want} == {"stop", "target", "time"}
    for g, w in zip(got, want):
        assert (g["how"], g["x"]) == w[:2] and g["net"] == pytest.approx(w[2], abs=.0011)


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_settle_refuses_when_not_tradable():
    flat = [[t, 110, 110, 110, 110] for t in _times()]
    c = {"code": "2455", "side": 1, "at": "10:02", "stop": 2, "target": None, "pc": 100}
    got = _js([[c, flat], [{**c, "side": -1}, flat], [c, flat[:30]], [c, None], [{**c, "at": "13:18"}, flat]])
    assert got[0] == {"bad": "鎖住買賣不到"} and "net" in got[1]                       # 漲停鎖住買不到,但賣得掉
    assert [x["bad"] for x in got[2:]] == ["沒有 K 棒"] * 3                           # K 棒沒到 13:20 不拿最後一根充數


def test_day_index_compares_with_market():
    p = lambda side, t, mv, far, close_t=None: {"first": {"side": side, "t": t, "price": 100.0}, "mfe": far[0], "mae": far[1], "close": {"move": mv, "net": mv - .23, **({"t": close_t} if close_t else {})}}
    day = {"series": [["09:01", 0, 0, 0.5], ["10:00", 0, 0, 1.0], ["13:35", 0, 0, 3.0]], "stats": {"up": 1, "down": 1, "avg_pct": 3.0, "mood": None}, "closed": True,
           "picks": {"1": p(1, "09:30", 2.5, (3.0, -1)), "2": p(-1, "10:00", -1.0, (0, -4)), "2#09:01": p(-1, "09:01", 0.4, (1, -1), "10:00")}}
    d = market.day_index(day)
    assert (d["long"]["n_far"], d["long"]["far_ok"], d["long"]["far_bad"], d["long"]["move"], d["long"]["mkt"]) == (1, 1, 0, 2.5, 2.5)
    assert (d["short"]["far_bad"], d["short"]["n_vs"], d["short"]["mkt"]) == (1, 2, -1.25)       # (-2.0 和翻向前的 -0.5) 平均


def test_save_k5_keeps_longer_and_stays_out_of_paper_accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(market, "K5_DIR", str(tmp_path / "market_k5"))
    bar = lambda n: ([{"t": t, "o": 1, "h": 2, "l": 1, "c": 2, "v": 9} for t in _times()[:n]], None)
    read = lambda: {k: len(v["b"]) for k, v in json.load(gzip.open(tmp_path / "market_k5" / "d.json.gz", "rt"))["stocks"].items()}
    market.save_k5("d", {"1": {}, "2#09:30": {}}, {"1": bar(54), "2": bar(50), "9": bar(54)})
    assert read() == {"1": 54, "2": 50}
    market.save_k5("d", {"1": {}, "2": {}}, {"1": bar(10), "2": bar(54)})
    assert read() == {"1": 54, "2": 54}
    assert os.path.basename(market.K5_DIR) not in ("bars5m", "bars5m_top")


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_flipped_records_still_pay_slippage():
    """翻向存成「代號#時間」,裡面有冒號;tick_of 遇到冒號回 0,兩邊都要照樣扣滑價。"""
    src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read().splitlines()
    pick = lambda head: next(x for x in src if x.startswith(head))
    js = "\n".join([pick("const isNum ="), pick("const tickOf ="), pick("const netSlip ="),
                    "const p = {first: {price: 120}, close: {net: 1}};console.log(JSON.stringify(['2455', '2455#09:31'].map(code => netSlip({...p, code}))))"])
    a, b = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert a == b == pytest.approx(1 - 2 * .5 / 120 * 100)
    fs = {"price": 120.0, "side": 1, "t": "09:31", "plan": {}}
    pk = {"first": fs, "plan_exit": {"exit": "time", "price": 121.0, "net": .6}}
    assert market.slip_net("2455#09:31", pk) == market.slip_net("2455", pk) < .6
