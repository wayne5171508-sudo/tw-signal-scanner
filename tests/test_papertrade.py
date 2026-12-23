import papertrade as P

BARS = [["09:00", 100, 101, 99, 100, 0], ["09:05", 100, 100.5, 98.9, 99, 0], ["09:10", 99, 103.5, 99, 103, 0],
        ["13:25", 103, 103, 102, 102.5, 0]]


def test_long_stop_skips_entry_bar():
    # 09:00 那根低點 99 在進場前,不算;09:05 跌破 99 才停損
    assert P.simulate({"t": "09:02", "side": 1, "entry": 100, "stop": 99, "target": 103}, BARS) == (99, "09:05", "停損")


def test_short_target_and_wrong_side_target_holds_to_close():
    assert P.simulate({"t": "09:02", "side": -1, "entry": 100, "stop": 104, "target": 99}, BARS) == (99, "09:05", "停利")
    assert P.simulate({"t": "09:02", "side": 1, "entry": 100, "stop": 90, "target": 99.5}, BARS) == (102.5, "13:25", "收盤")


def test_run_day_respects_limit_and_one_per_code():
    pick = lambda t, px: {"name": "", "first": {}, "hist": [{"t": t, "vc": "warn", "side": 1, "price": px, "plan": {"stop": 1}},
                                                            {"t": t, "vc": "na", "side": 1, "price": px, "plan": {"stop": px * 0.99, "target": px * 1.03}}]}
    picks = {"A": pick("09:02", 100), "B": pick("09:03", 400), "C": pick("09:04", 250), "D": pick("09:05", 200)}
    d = P.run_day("x", picks, {k: BARS for k in picks})
    assert [t["code"] for t in d["trades"]] == ["A", "B", "D"]   # C 會讓額度超過 90 萬就跳過,D 剛好補滿
    assert d["used"] <= P.LIMIT and d["trades"][0]["lots"] == 3


def test_rules_account_only_first_round_with_rule():
    plan = {"stop": 99, "target": 103}
    picks = {"A": {"first": {"t": "09:20", "vc": "warn", "side": -1, "price": 100, "plan": plan, "rule": "多空分數放空"},
                   "hist": [{"t": "09:20", "vc": "warn", "side": -1, "price": 100, "plan": plan}]},
             "B": {"first": {"t": "09:01", "vc": "na", "side": 1, "price": 100, "plan": plan, "rule": None},   # 現行會做,規則組不做
                   "hist": [{"t": "09:01", "vc": "na", "side": 1, "price": 100, "plan": plan}]},
             "C": {"first": {"t": "09:21", "vc": "bad", "side": 1, "price": 100, "plan": plan, "rule": "多空分數做多"}, "hist": []}}
    assert [c["code"] for c in P.candidates(picks, rules=True)] == ["A"]
    assert [c["code"] for c in P.candidates(picks)] == ["B"]


# ---------- 嚴格組 ----------
def _k(*rows):
    return [[t, o, h, l, c, 0] for t, o, h, l, c in rows]


CALM = [("09:00", 50, 50.2, 49.8, 50), ("09:05", 50, 50.2, 49.8, 50), ("09:10", 50, 50.2, 49.8, 50), ("09:15", 50, 50.2, 49.8, 50)]
SIG = {"code": "2330", "name": "", "t": "09:20", "side": -1, "target": 48.0}


def _pick(t, target=48.0, side=-1, vc="na"):
    return {"name": "", "first": {}, "hist": [{"t": t, "vc": vc, "side": side, "price": 50, "plan": {"target": target}}]}


def test_strict_signal_window_and_side():
    picks = {"A": _pick("09:14"), "B": _pick("09:15"), "C": _pick("12:31"), "D": _pick("10:00", side=1), "E": _pick("10:00", vc="warn")}
    assert [c["code"] for c in P.strict_signals(dict(picks, **{"2883": _pick("10:00")}))] == ["B"]      # 金融股不做


def test_strict_state_gates():
    up, down, noisy = [100, 120] * 60, [-100, -120] * 60, [1000, -990] * 60
    assert P.strict_state(up[:119]) == "驗證中" and P.strict_state(up) == "有用"
    assert P.strict_state(down[:59]) == "驗證中" and P.strict_state(down[:60]) == "淘汰"
    assert P.strict_state(down[:60] + [9000] * 60) == "淘汰"           # 期中淘汰後不能翻案
    assert P.strict_state(noisy) == "還不能證明"


def test_strict_plan_uses_only_finished_bars_and_next_open():
    # 09:20 出訊號:09:20 那根還沒收完(振幅很大也不能用),進場用 09:25 開盤再差 1 檔
    bars = _k(*CALM, ("09:20", 50, 54, 46, 50), ("09:25", 50, 50.1, 49.9, 50))
    p, why = P.strict_plan(SIG, bars, 50)
    assert why is None and p["entry_t"] == "09:25" and p["entry"] == 49.9
    assert p["stop"] == 50.5            # 0.4 × 1.5 = 0.6
    assert P.strict_plan({**SIG, "target": 49.9}, bars, 50)[1] == "已錯過"
    assert P.strict_plan({**SIG, "target": 49.0}, bars, 50)[1] == "賺賠比不到 1"      # 表面 0.9 對 0.6,扣掉滑價和費稅後賺的比較少
    assert P.strict_plan({**SIG, "target": None}, bars, 50)[1] == "沒有停利"
    assert P.strict_plan(SIG, bars, 45.9)[1] == "停損在漲停外"


def test_strict_exit_gap_slippage_and_limit_lock():
    p = {"code": "2330", "entry": 49.95, "entry_t": "09:25", "stop": 50.6, "target": 48.0, "up": 55.0}
    assert P.strict_exit(p, _k(("09:25", 50, 50.7, 47, 50))) == (50.7, "09:25", "停損")       # 進場那根就檢查,兩個都碰到算停損
    assert P.strict_exit(p, _k(("09:25", 50, 50.1, 49.9, 50), ("09:30", 52, 52.5, 51, 52))) == (52.1, "09:30", "停損")
    lock = ("09:30", 55, 55, 55, 55)
    assert P.strict_exit(p, _k(("09:25", 50, 50.1, 49.9, 50), lock, ("09:35", 54, 54.5, 53, 54))) == (54.1, "09:35", "停損")
    assert P.strict_exit(p, _k(("09:25", 50, 50.1, 49.9, 50), lock, ("13:25", 55, 55, 55, 55))) == (55, "13:25", "鎖漲停")
    assert P.strict_exit(p, _k(("09:25", 50, 50.1, 49.9, 50), ("13:20", 49, 49.2, 48.9, 49.1), ("13:25", 60, 60, 60, 60))) == (49.15, "13:20", "收盤")


def test_strict_day_risk_caps_do_not_peek():
    flat = _k(*CALM, ("09:20", 50, 50.1, 49.9, 50), ("09:25", 50, 50.1, 49.9, 50), ("09:30", 50, 60, 49.9, 50), ("13:20", 50, 50, 50, 50))
    codes = [str(1101 + i) for i in range(6)]
    d = P.strict_day("x", {c: _pick("09:20") for c in codes}, {c: flat for c in codes}, {c: 50 for c in codes}, 100_000)
    assert len(d["trades"]) == 3 and d["skip"] == {"當天風險用完": 3}      # 同時進場:只看計畫風險,不能先知道結果
    assert all(t["risk"] <= 1000 for t in d["trades"]) and sum(t["risk"] for t in d["trades"]) <= 3000
    big = _k(*[(b[0],) + tuple(x * 10 for x in b[1:5]) for b in flat])
    assert P.strict_day("x", {"2330": _pick("09:20", 480)}, {"2330": big}, {"2330": 500}, 100_000)["skip"] == {"1 張就超過 1%": 1}
