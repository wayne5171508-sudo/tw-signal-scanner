"""盤中流程提速:觸及回測跨輪沿用、慢來源移到背景。"""
import datetime as dt
import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import intraday  # noqa: E402
import loop  # noqa: E402
import news  # noqa: E402

RUN = dt.datetime(2026, 12, 22, 9, 30, 35, tzinfo=intraday.TAIPEI)


def _series():
    rnd, c, out = random.Random(1), 100.0, []
    for i in range(40):
        o, c = c, round(c * (1 + rnd.uniform(-0.03, 0.03)), 2)
        out.append({"d": f"d{i:02d}", "o": o, "h": max(o, c) + 1, "l": min(o, c) - 1, "c": c, "v": 1000 + i})
    return out


def test_touch_memo_survives_reload_and_tracks_input(monkeypatch):
    monkeypatch.setattr(loop, "TOUCH_MEMO", {})
    s = _series()
    first = loop.fresh_intraday()
    want = first.compute_touch_stats(s, {}, 1.0)
    got = first.touch_stats("2330", s, {}, 1.0)
    assert got == want
    got["days"] = -1                                   # 呼叫端改到結果,不能汙染下一輪
    second = loop.fresh_intraday()
    real, calls = second.compute_touch_stats, []
    monkeypatch.setattr(second, "compute_touch_stats", lambda *a: calls.append(1) or real(*a))
    assert second.touch_stats("2330", _series(), {}, 1.0) == want and not calls
    s[-1]["c"] += 0.5                                  # 除權息調整、收盤後重抓會改到日K:一定要重算
    assert second.touch_stats("2330", s, {}, 1.0) == real(s, {}, 1.0) and calls
    assert second.touch_stats("2330", s, {}, 0.1) == real(s, {}, 0.1) and len(calls) == 2


def test_side_fetches_run_in_background(monkeypatch):
    gate = threading.Event()
    uni = {"date": "2026-12-22", "ok": {"twse": 1, "tpex": 1}, "stocks": {"2330": 1, "6488": 1}}
    monkeypatch.setattr(intraday, "load_json_safe", lambda path, default: uni)
    monkeypatch.setattr(news, "update_news", lambda *a: gate.wait(5) and {"items": []})
    monkeypatch.setitem(sys.modules, "news", news)
    order = []
    monkeypatch.setattr(intraday, "load_trade_flags", lambda t: gate.wait(5) and (time.sleep(0.05), order.append("自選股")) and {"flags": {}})
    monkeypatch.setattr(intraday, "load_market_flags", lambda t, codes: order.append("全市場") or codes)
    jobs = intraday.start_side_fetches(RUN)
    assert not any(j.done() for j in jobs)             # 慢來源沒回來也不會卡住主流程
    gate.set()
    assert [j.result(5) for j in jobs] == [{"items": []}, {"flags": {}}, ["2330", "6488"]]
    assert order == ["自選股", "全市場"]               # 同一批網址排隊抓,不同時打
    uni["ok"].pop("tpex")                              # 名單沒抓齊:不能拿半份名單去抓全市場限制
    assert intraday.start_side_fetches(RUN)[2] is None


def test_news_sources_keep_order_and_status(monkeypatch):
    class R:
        def __init__(self, code_key): self.k = code_key
        def raise_for_status(self): pass
        def json(self): return [{self.k: "2330", "主旨": self.k, "發言日期": "1151222", "發言時間": "93000"}]

    def get(url, **_k):
        if url.endswith("_L"):
            time.sleep(0.05)                           # 第一個來源較慢,順序仍要照 SOURCES
        return R(dict(news.SOURCES)[url])
    monkeypatch.setattr(news.requests, "get", get)
    out = news.update_news(["2330"], RUN, lambda p, d: {}, lambda *a, **k: None)
    assert [x["title"] for x in out["items"]] == ["公司代號", "SecuritiesCompanyCode"]
    assert list(out["status"].items()) == [("t187ap04_L", "ok"), ("mopsfin_t187ap04_O", "ok")]
