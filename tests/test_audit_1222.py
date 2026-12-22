"""2026-12-22 架構檢查修掉的問題,各留一個測試。"""
import datetime as dt
import types
from zoneinfo import ZoneInfo

import intraday
import market
import scan
import sjquote
import tradingday

TPE = ZoneInfo("Asia/Taipei")


def test_quote_lag_only_counts_during_continuous_trading():
    t = dt.datetime(2026, 12, 3, 10, 25, tzinfo=TPE)
    assert intraday.quote_lag(t, t.timestamp() - 900) == 900 > intraday.QUOTE_LAG_MAX
    close = dt.datetime(2026, 12, 3, 13, 37, tzinfo=TPE)            # 收盤後最後一筆停在 13:30 是正常的
    assert intraday.quote_lag(close, close.timestamp() - 420) == 0


def test_late_1m_bars_do_not_finish_a_5m_bar(tmp_path, monkeypatch):
    monkeypatch.setattr(intraday, "K1M_CACHE_FILE", str(tmp_path / "k1m.json"))
    last = {"m": 558}                                               # 09:18 為止,09:15 那根還缺兩分鐘
    monkeypatch.setattr(intraday.sjquote, "kbars_1m",
                        lambda codes, day, budget=40: {c: [[m, 1, 1, 1, 1, 1] for m in range(541, last["m"] + 1)] for c in codes})
    at = lambda m, s: dt.datetime(2026, 12, 3, 9, m, s, tzinfo=TPE)
    ends = lambda t: intraday.load_k5(t, ["A"])["A"][0][-1]["t"]
    assert ends(at(20, 40)) == "09:10"
    last["m"] = 560
    assert ends(at(21, 40)) == "09:15"                              # 到齊了就補上
    last["m"] = 563
    assert ends(at(27, 40)) == "09:20"                              # 冷門股真的沒成交,等夠久就算收完


def test_thin_stock_only_steps_back_one_bar(tmp_path, monkeypatch):
    monkeypatch.setattr(intraday, "K1M_CACHE_FILE", str(tmp_path / "k1m.json"))
    monkeypatch.setattr(intraday.sjquote, "kbars_1m",
                        lambda codes, day, budget=40: {c: [[m, 1, 1, 1, 1, 1] for m in range(541, 548)] for c in codes})   # 最後成交 09:07
    bars, nxt, _ = intraday.load_k5(dt.datetime(2026, 12, 3, 9, 20, 40, tzinfo=TPE), ["B"])["B"]
    assert bars[-1]["t"] == "09:05" and nxt is None                 # 不能把 09:05 的開盤價當成下一根進場價


def test_ticks_sharing_a_timestamp_are_all_counted(monkeypatch):
    ns = int(dt.datetime(2026, 12, 3, 9, 1, tzinfo=TPE).timestamp()) * 10**9
    tk = types.SimpleNamespace(ts=[ns] * 3, close=[10] * 3, volume=[10, 20, 30], tick_type=[1, 1, 2])
    fake_sj = types.SimpleNamespace(constant=types.SimpleNamespace(TicksQueryType=types.SimpleNamespace(RangeTime=1)))
    monkeypatch.setitem(__import__("sys").modules, "shioaji", fake_sj)
    monkeypatch.setattr(sjquote, "_login", lambda: object())
    monkeypatch.setattr(sjquote, "_query_many", lambda *a, **k: ([("A", tk, None)], False))
    st = sjquote.tick_flow(["A"], "2026-12-03", {}, "09:02:00")
    assert (st["A"]["out"], st["A"]["in"]) == (30, 30)
    st = sjquote.tick_flow(["A"], "2026-12-03", st, "09:03:00")     # 同一批再抓一次不能重複算
    assert (st["A"]["out"], st["A"]["in"]) == (30, 30)


def test_2027_holidays():
    d = dt.date
    assert not tradingday.is_trading_day(d(2027, 1, 1)) and tradingday.is_trading_day(d(2027, 1, 4))
    assert tradingday.previous_trading_day(d(2027, 2, 11)) == d(2027, 2, 1)


def test_yesterdays_quote_is_stale():
    ts = lambda d: {"200007": int(dt.datetime(2026, 12, d, 13, 30, tzinfo=TPE).timestamp())}
    assert intraday.is_stale_day(ts(21), "2026-12-22") and not intraday.is_stale_day(ts(22), "2026-12-22")
    assert not intraday.is_stale_day(None, "2026-12-22") and not intraday.is_stale_day({}, "2026-12-22")


def test_broken_track_record_is_never_overwritten(tmp_path, monkeypatch):
    f = tmp_path / "track_record.json"
    f.write_text('[{"code": "2330", ')                              # 寫到一半的檔案
    monkeypatch.setattr(scan, "TRACK_RECORD_FILE", str(f))
    monkeypatch.setattr(scan, "load_previous_flagged_stocks", lambda d: (None, []))
    assert scan.compute_track_record("2026-12-22", "20261201")[0] == []
    assert f.read_text() == '[{"code": "2330", '


def test_day_range_takes_the_larger_of_yesterday_and_today():
    q = {"high": 102, "low": 100, "last": 100}
    assert market.day_range(q, [105, 100, 100, "名"]) == 5 and market.day_range(q, None) == 2
    assert market.day_range({"last": 100}, None) is None
