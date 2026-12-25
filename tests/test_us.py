"""首頁美股區塊:風向門檻要和 overnight.py 一致,時間切換和夜盤判斷不能錯。"""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import intraday  # noqa: E402
import overnight  # noqa: E402

TPE = ZoneInfo("Asia/Taipei")
SRC = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")


def _at(*a):
    return int(dt.datetime(*a, tzinfo=TPE).timestamp())


def _js(expr, data=None):
    pick = lambda head: next(x for x in SRC.splitlines() if x.startswith(head))
    a, b = SRC.index("const TXF = "), SRC.index("let MKT = ")
    js = "\n".join([pick("const isNum ="), pick("const hmMin ="), SRC[a:b],
                    f"const D = JSON.parse(require('fs').readFileSync(0));console.log(JSON.stringify({expr}))"])
    return json.loads(subprocess.run(["node", "-e", js], input=json.dumps(data), capture_output=True, text=True, check=True).stdout)


def test_wind_matches_overnight():
    cases = [(t, s) for t in (None, -2, -.3, -.29, 0, .29, .3, 2) for s in (None, -1, -.99, 0, .99, 1)]
    got = _js("D.map(([t, s]) => { const w = windOf(t, s, {}); return w ? [w.wind, w.basis] : [null, null]; })", cases)
    assert [tuple(x) for x in got] == [overnight.classify(*c) for c in cases]


def test_auto_switch_never_covers_taiwan_session():
    day = lambda h, m: _at(2026, 12, 28, h, m) * 1000
    ts = [day(0, 0), day(8, 44), day(8, 45), day(13, 50), day(20, 59), day(21, 0)]
    assert _js("D.map(usAuto)", ts) == [True, True, False, False, False, True]


def test_night_session_matches_overnight():
    now = dt.datetime(2026, 12, 28, 23, 0, tzinfo=TPE)
    ts = [_at(2026, 12, 28, h, m) for h, m in ((4, 59), (5, 5), (5, 6), (8, 45), (13, 44), (14, 59), (15, 0), (22, 59))] + [_at(2026, 12, 24, 23, 0)]
    assert _js("D[1].map(t => isNight(t, D[0]))", [now.timestamp() * 1000, ts]) == [overnight._is_night(t, now) for t in ts]


def test_wind_uses_live_night_or_saved_snapshot():
    on = {"latest": "2026-12-28", "stats": {"th_txf": .3, "th_sox": 1},
          "days": {"2026-12-28": {"date": "2026-12-28", "wind": "順風", "basis": "夜盤", "items": [{"code": overnight.TXF, "pct": 1.2}]}}}
    q = lambda ts, p: {overnight.TXF: {"pct": p, "ts": ts}}
    noon, night, sat = _at(2026, 12, 28, 12, 0), _at(2026, 12, 28, 23, 0), _at(2027, 1, 2, 10, 0)
    run = lambda now, quotes, o=on: _js("usWind(D[0] * 1000, D[1], D[2])", [now, quotes, o])
    assert run(noon, q(noon, -3))["wind"] == "順風" and run(noon, q(noon, -3))["date"] == "2026-12-28"      # 白天是日盤,不能當夜盤
    assert run(night, q(night - 60, -.5)) == {"wind": "逆風", "basis": "夜盤", "p": -.5, "live": True}
    assert run(sat, q(_at(2027, 1, 2, 4, 59), .1)) == {"wind": "中性", "basis": "夜盤", "p": .1, "live": False}
    assert run(night, q(night, None))["wind"] == "順風" and run(night, None)["wind"] == "順風"
    assert run(noon, None, None) is None
    old = q(_at(2026, 12, 28, 4, 59), -2)                                                # 今天已經開過盤:早上那段夜盤不能說成下一個交易日
    done = {**on, "days": {"2026-12-28": {**on["days"]["2026-12-28"], "outcome": {"gap": 1.0}}}}
    assert run(night, old, done)["date"] == "2026-12-28"
    assert run(night, q(night - 60, -.5), done)["live"] is True
    assert run(night, old) == {"wind": "逆風", "basis": "夜盤", "p": -2, "live": False}      # 台股休市沒開盤,仍是下一個交易日


def test_us_session_state():
    f = lambda now, last: _js("usState(D[0] * 1000, D[1] * 1000)", [now, last])
    t = _at(2026, 12, 28, 23, 0)
    assert f(t, t - 60) == "open" and f(t, t - 3600) == "stale"
    assert f(_at(2026, 12, 28, 21, 30), t) == "pre" and f(_at(2026, 12, 29, 5, 0), t) == "closed"
    assert f(_at(2026, 7, 6, 21, 30), _at(2026, 7, 6, 21, 30)) == "open"                 # 夏令時間 21:30 開
    assert f(_at(2026, 12, 25, 23, 0), _at(2026, 12, 25, 5, 0)) == "stale"               # 聖誕節休市
    assert f(_at(2026, 12, 27, 23, 0), t) == "closed"                                    # 週日


def test_us_groups_point_to_real_watch_groups():
    names = {g for gs in _js("US_GROUPS.map(g => g[1])") for g in gs}
    assert names and names <= set(intraday.WATCH_GROUPS)
    codes = [c for m in _js("US_GROUPS.map(g => Object.keys(g[2]))") for c in m]
    assert len(codes) == len(set(codes)) and all(re.fullmatch("[A-Z]+", c) for c in codes)
