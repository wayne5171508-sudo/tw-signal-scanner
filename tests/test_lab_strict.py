"""當沖規則回測嚴格版(daytrade_lab.apply_strict):選股不偷看、滑價方向、鎖漲跌停、holds 只會更嚴。"""
import copy
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daytrade_lab as L  # noqa: E402

TIMES = [f"{m // 60:02d}:{m % 60:02d}" for m in range(540, 810, 5)]   # 09:00 ~ 13:25


def _day(px=100.0, over=None, v=1000):
    """整天同價的 5 分K;over = {時間: (o, h, l, c)}。"""
    return [dict(zip("tohlcv", (t, *(over or {}).get(t, (px,) * 4), v))) for t in TIMES]


def _dates(n):
    return [f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(n)]


def test_hot_uses_only_past_days(monkeypatch):
    monkeypatch.setattr(L, "TOP_N", 2)
    ds = _dates(22)
    data = {c: {d: _day(v=v) for d in ds} for c, v in (("1111", 300), ("2222", 200), ("3333", 100))}
    data["3333"][ds[20]] = _day(v=10 ** 9)            # 第 21 天當天爆量
    hot = L.hot_by_day({"1111": data["1111"]}, {c: data[c] for c in ("2222", "3333")})
    assert sorted(hot) == ds[20:]                     # 前 20 天資料不足,整天不計
    assert hot[ds[20]] == {"1111", "2222"}            # 當天爆量不能算進當天
    assert "3333" in hot[ds[21]]                      # 隔天才算得到
    # 當天有沒有 K 棒也不影響名單(名額不會因為偷看當天而遞補)
    del data["2222"][ds[20]]
    assert L.hot_by_day(data)[ds[20]] == {"1111", "2222"}
    # 能排名的不到 TOP_N 檔:排不出名次,整天不計
    assert L.hot_by_day({"1111": data["1111"]}) == {}


def test_slippage_is_always_adverse():
    flat = _day()
    # 100 元一檔 0.5:多單買 100.5 賣 99.5(100 元以上一檔 0.5)、空單賣 99.5 買 100.5
    assert L.simulate_strict("2330", flat, 1, "long", 5, None, 100)[0] == pytest.approx((99.5 / 100.5 - 1) * 100)
    assert L.simulate_strict("2330", flat, 1, "short", 5, None, 100)[0] == pytest.approx((1 - 100.5 / 99.5) * 100)
    dip, pop = _day(200, {"10:00": (200, 200, 190, 200)}), _day(200, {"10:00": (200, 210, 200, 200)})
    # 停損:觸價之後再差 1 檔
    r, why, _ = L.simulate_strict("2330", dip, 1, "long", 2, None, 200)
    assert why == "stop" and r == pytest.approx(-2 - 0.5 / 200.5 * 100)
    r, why, _ = L.simulate_strict("2330", pop, 1, "short", 2, None, 200)
    assert why == "stop" and r == pytest.approx(-2 - 0.5 / 199.5 * 100)
    # 停利是限價單,不加滑價
    assert L.simulate_strict("2330", pop, 1, "long", 2, 3, 200) == (3, "target", None)
    assert L.simulate_strict("2330", dip, 1, "short", 2, 3, 200) == (3, "target", None)


def test_short_locked_limit_up_exits_late():
    lock = (110.0,) * 4
    times = [t for t in TIMES if "10:00" <= t < "11:00"]
    over = {t: lock for t in times}
    over["11:00"] = (109, 110, 108, 108)
    r, why, mark = L.simulate_strict("2330", _day(100, over), 1, "short", 1.5, None, 100)
    assert (why, mark) == ("stop", "late") and r == pytest.approx((1 - 109.5 / 99.5) * 100)
    # 整天沒打開:用最後收盤價並標記,成交價不超過漲停
    over = {t: lock for t in TIMES if t >= "10:00"}
    r, why, mark = L.simulate_strict("2330", _day(100, over), 1, "short", 1.5, None, 100)
    assert mark == "stuck" and r == pytest.approx((1 - 110 / 99.5) * 100)
    # 13:20 才要出場也一樣要看鎖住:13:25 打開就在那根出
    over = {"13:20": lock, "13:25": (108, 108, 108, 108)}
    r, why, mark = L.simulate_strict("2330", _day(100, over), 1, "short", 50, None, 100)
    assert (why, mark) == ("close", "late") and r == pytest.approx((1 - 108.5 / 99.5) * 100)


def test_long_locked_limit_down_exits_late():
    over = {t: (90.0,) * 4 for t in ("10:00", "10:05")}
    over["10:10"] = (92, 93, 90, 93)
    r, why, mark = L.simulate_strict("2330", _day(100, over), 1, "long", 1.5, None, 100)
    assert (why, mark) == ("stop", "late") and r == pytest.approx((91.9 / 100.5 - 1) * 100)


def test_cannot_enter_when_locked():
    up, dn = (110.0,) * 4, (90.0,) * 4
    assert L.simulate_strict("2330", _day(100, {"09:05": up}), 1, "long", 1, None, 100) is None
    assert L.simulate_strict("2330", _day(100, {"09:05": dn}), 1, "short", 1, None, 100) is None
    # 進場前一根已鎖漲停、這根開在漲停:空單也不進,即使這根後來打開(不偷看)
    opened = {"09:00": up, "09:05": (110, 110, 105, 105)}
    assert L.simulate_strict("2330", _day(105, opened), 1, "short", 1, None, 100) is None
    # 進場後才鎖住的空單不能事後剔除
    assert L.simulate_strict("2330", _day(110, {"09:00": (105, 110, 105, 110)}), 1, "short", 1, None, 100) is not None


@pytest.mark.parametrize("before,exit_px,after", [(True, 90, True), (True, 110, False), (False, 90, False)])
def test_holds_only_gets_stricter(monkeypatch, before, exit_px, after):
    monkeypatch.setattr(L, "TOP_N", 1)
    ds = _dates(60)
    last = lambda j: exit_px + (j % 3) * 0.5  # noqa: E731
    data = {"2330": {d: _day(100, {"13:20": (last(j),) * 4}) for j, d in enumerate(ds)}}
    closes = {"2330": {"2025-12-31": 100.0}}
    best = {"stop": 50, "target": None, "train": {"n": 1}, "test": {"n": 2}}
    res = {"gap5_short": {"best": best, "holds": before, "since": ds[25]}}
    old = copy.deepcopy(res)
    entries = [("gap5_short", "2330", d, 1) for d in ds]
    L.apply_strict(res, [(data, closes, entries), ({}, {}, [])], "9999")
    r = res["gap5_short"]
    assert r["strict"]["train"]["n"] == 5 and r["strict"]["test"]["n"] == 35     # 前 20 天不計;切點用登記日
    assert r["holds"] is after and r["holds_before_strict"] is before
    assert r["best"] == old["gap5_short"]["best"] and r["since"] == ds[25]       # 盤中要讀的參數不動


def test_trades_unchanged_when_collecting_entries():
    data = {"2330": {"2026-01-02": _day(106)}}
    closes, got = {"2330": {"2026-01-01": 100.0}}, []
    assert L.trades_for(data, closes, {}) == L.trades_for(data, closes, {}, None, got)
    assert ("gap5_short", "2330", "2026-01-02", 1) in got


@pytest.mark.parametrize("bad", [{"error": "x"}, None, "x"])
def test_top_universe_keeps_old_list_on_bad_payload(monkeypatch, tmp_path, capsys, bad):
    f = tmp_path / "top.json"
    monkeypatch.setattr(L, "UNIVERSE_FILE", str(tmp_path / "none.json"))
    f.write_text('{"date": "2026-12-22", "codes": ["2330"]}')
    monkeypatch.setattr(L, "TOP_FILE", str(f))
    monkeypatch.setattr(L.requests, "get", lambda *a, **k: type("R", (), {"json": lambda self: bad})())
    assert L.fetch_top_universe("2026-12-23")["codes"] == ["2330"]
    assert "沿用 2026-12-22 的舊名單" in capsys.readouterr().out             # 停更要看得到


def _universe(date="2026-12-24", ok=("twse", "tpex")):
    codes = [str(1101 + i) for i in range(250)]
    return {"date": date, "ok": {k: 100 for k in ok}, "stocks": {**{c: 1000 for c in codes}, "9999": 5},
            "hlc": {c: [1, 1, 10 + i, f"股{c}"] for i, c in enumerate(codes)}}      # 9999 沒有收盤價 → 不排


@pytest.mark.parametrize("uni,downloads", [(_universe(), 0), (_universe(date="2026-12-23"), 1), (_universe(ok=("twse",)), 1)])
def test_top_universe_uses_morning_file_before_download(monkeypatch, tmp_path, uni, downloads):
    top, u = tmp_path / "top.json", tmp_path / "universe.json"
    top.write_text('{"date": "2026-12-18", "codes": ["2330"]}')
    u.write_text(json.dumps(uni))
    monkeypatch.setattr(L, "TOP_FILE", str(top))
    monkeypatch.setattr(L, "UNIVERSE_FILE", str(u))
    calls = []
    monkeypatch.setattr(L, "download_top", lambda: calls.append(1) or [])
    got = L.fetch_top_universe("2026-12-24")
    assert len(calls) == downloads
    if downloads:
        assert got["date"] == "2026-12-18"                                   # 不是今天的或只有一邊:不能拿來排
    else:
        assert got["date"] == "2026-12-24" and len(got["codes"]) == 200 and got["codes"][0] == "1350"
        assert got["names"]["1350"] == "股1350" and json.loads(top.read_text()) == got
