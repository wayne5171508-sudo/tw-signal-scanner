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
    b.save()
    with open(os.path.join(top, "add", "2026-12-24-133800.json.gz"), "wb") as f:
        f.write(b"\x1f\x8bbroken")                   # 壞掉的補丁跳過,不影響其他天
    day = daytrade_lab.load_bars_archive(top)["2026-12-21"]["stocks"]
    assert (day["1101"]["pc"], day["1102"]["pc"], day["2330"]["pc"]) == (1, 7, 5)
    assert papertrade._bars("2026-12-21", sj_backfill.load_adds(top)) == {c: x["b"] for c, x in day.items()}


def test_post_close_scripts_import_without_heavy_packages():
    """bear.yml / score-backtest.yml 只裝 requests:回測和模擬帳戶不能因為匯入回補程式就需要永豐或 pandas。"""
    import subprocess
    code = ("import sys\nfor m in ('shioaji', 'pandas', 'numpy', 'lxml'): sys.modules[m] = None\n"
            "import daytrade_lab, papertrade")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
