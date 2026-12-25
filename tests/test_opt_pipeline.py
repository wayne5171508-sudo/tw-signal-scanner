"""前 200 大 5 分K 補丁檔:已存在的日檔不重寫,讀的時候疊得回來。"""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daytrade_lab  # noqa: E402
import papertrade  # noqa: E402
import sj_backfill  # noqa: E402


def _entry(px, s="sj"):
    return {"pd": "2026-12-18", "pc": px, "b": [["13:20", px, px, px, px, 1000]], "s": s}


def test_top_archive_appends_instead_of_rewriting(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    top = os.path.join("data", "bars5m_top")
    os.makedirs(top)
    old = os.path.join(top, "2026-12-21.json.gz")
    with gzip.open(old, "wt") as f:
        json.dump({"date": "2026-12-21", "source": "x", "stocks": {"1101": _entry(1), "1102": _entry(2, "yahoo")}, "idx": []}, f)
    before = open(old, "rb").read()

    a = sj_backfill.Archive(top, {}, "2026-12-22-133800")
    a.put("2026-12-21", "1102", _entry(3))
    a.put("2026-12-22", "1101", _entry(4))
    a.save()                                        # 每 40 檔存一次:第二批仍要認得當天檔是這次新建的
    a.put("2026-12-21", "2330", _entry(5))
    a.put("2026-12-22", "2330", _entry(6))
    a.save()
    assert a.save() == 0
    assert open(old, "rb").read() == before
    with gzip.open(os.path.join(top, "2026-12-22.json.gz"), "rt") as f:
        assert set(json.load(f)["stocks"]) == {"1101", "2330"}
    with gzip.open(os.path.join(top, "add", "2026-12-22-133800.json.gz"), "rt") as f:
        assert {d: set(x) for d, x in json.load(f).items()} == {"2026-12-21": {"1102", "2330"}}

    b = sj_backfill.Archive(top, {}, "2026-12-23-133800")
    assert b.is_sj("2026-12-21", "2330") and b.is_sj("2026-12-21", "1102")   # 不會每晚重抓
    b.put("2026-12-21", "1102", _entry(7))
    b.put("2026-12-21", "1101", _entry(8))         # 日檔裡本來就是永豐的,重抓後補丁要蓋過它
    b.save()
    with open(os.path.join(top, "add", "2026-12-24-133800.json.gz"), "wb") as f:
        f.write(b"\x1f\x8bbroken")                   # 壞掉的補丁跳過,不影響其他天
    day = daytrade_lab.load_bars_archive(top)["2026-12-21"]["stocks"]
    assert (day["1101"]["pc"], day["1102"]["pc"], day["2330"]["pc"]) == (8, 7, 5)
    assert papertrade._bars("2026-12-21", sj_backfill.load_adds(top)) == {c: x["b"] for c, x in day.items()}


def test_index_close_uses_exchange_value_and_beats_yahoo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = os.path.join("data", "bars5m")
    os.makedirs(folder)
    raw = [["09:00", 1, 1, 1, 1], ["13:25", 100, 100, 100, 100]]        # 永豐只到 13:25 左右
    a = sj_backfill.Archive(folder, {"2026-12-22": raw, "2026-12-23": raw})
    for d in ("2026-12-22", "2026-12-23"):
        a.put(d, "2330", _entry(5))
    a.save()
    pages = {"20261201": {"fields": ["日期", "成交股數", "發行量加權股價指數"], "data": [["115/12/22", "1", "1,099.5"], ["115/12/24", "1", "7"]]}}
    monkeypatch.setattr(sj_backfill.tradingday, "_fetch_json", lambda url: pages[url.split("date=")[1][:8]])   # 11 月抓不到
    closes = sj_backfill.official_index_close(sj_backfill.datetime(2026, 12, 25, 14, 0, tzinfo=sj_backfill.TAIPEI))
    assert closes == {"2026-12-22": 1099.5, "2026-12-24": 7.0}
    a = sj_backfill.Archive(folder, {"2026-12-22": raw})
    a.fix_idx_close(closes)
    assert a.save() == 1                                                 # 23 日沒公布、24 日沒有檔 → 不動
    a = sj_backfill.Archive(folder, {"2026-12-22": raw})
    a.put("2026-12-22", "2317", _entry(6))                               # 之後補別檔股票,不可以把校正過的大盤蓋回去
    a.fix_idx_close(closes)
    a.save()
    arc = daytrade_lab.load_bars_archive(folder)
    assert arc["2026-12-22"]["idx"] == [raw[0], ["13:25", 100, 1099.5, 100, 1099.5]] and set(arc["2026-12-22"]["stocks"]) == {"2330", "2317"}
    assert arc["2026-12-23"]["idx"] == raw
    yahoo = [{"t": "13:25", "o": 7, "h": 7, "l": 7, "c": 7}]
    arc["2026-12-23"]["source"] = "Yahoo Finance 5m"
    idx = {"2026-12-22": yahoo, "2026-12-23": yahoo}
    daytrade_lab.merge_archive({}, {}, idx, arc)
    assert idx["2026-12-22"][-1]["c"] == 1099.5 and idx["2026-12-23"] == yahoo


def test_post_close_scripts_import_without_heavy_packages():
    """bear.yml / score-backtest.yml 只裝 requests:回測和模擬帳戶不能因為匯入回補程式就需要永豐或 pandas。"""
    import subprocess
    code = ("import sys\nfor m in ('shioaji', 'pandas', 'numpy', 'lxml'): sys.modules[m] = None\n"
            "import daytrade_lab, papertrade")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
