#!/usr/bin/env python3
"""
永豐歷史 1 分K 回補當沖回測樣本(sj_backfill.yml 每晚跑;盤中迴圈收盤後也會跑一次補今天)

為什麼要換:原本回測用 Yahoo 5 分K,只有最近 60 天,而且量不完整(10/28 實測 1316 只有正式成交量的 44%),
量能倍數會失真;盤中又已經改用永豐,回測和盤中資料來源不一樣。永豐 1 分K 有一年以上、量是完整的。

做法:
- 股票 = 自選股(不含 ETF)+ 成交值前 200 大(data/top_universe.json),寫進和原本一樣的存檔
  data/bars5m/日期.json.gz(自選股)、data/bars5m_top/日期.json.gz(其他),daytrade_lab.py 不用改就會讀到。
- 前 200 大已經存在的日檔不重寫:新進榜的股票補歷史時,新增的部分另存 data/bars5m_top/add/執行時間.json.gz,
  讀的時候用 load_adds() 疊上去。以前為了幾檔新股票每次重寫約 250 個日檔,是 git 歷史變大的主因。
- 一檔一次查詢整段期間,1 分K 組成 5 分K(和盤中 sjquote.to_5m 同一套),量換成「股」(× 1000,和 Yahoo 存檔同單位)。
  每一天記下前一交易日收盤(pd/pc),同一檔所有日子都換成永豐,才不會同一檔前後天資料來源不同、量能倍數失真。
- 已經是永豐的(s == "sj")不重抓;Yahoo 的會被覆蓋。加權指數 5 分K 也換成永豐(IX0001)。
- 每天資料用量上限 500MB:剩下不到 --min-remaining-mb 就停,剩下的明天晚上繼續。
- 已知限制:價格沒有還原除權息,除權息當天的「前一日收盤」是未調整的價格(一檔一年只有一兩天)。

用法:python sj_backfill.py [--days 380] [--max-seconds 3000] [--min-remaining-mb 120]
"""

import argparse
import glob
import gzip
import json
import os
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import sjquote
import tradingday

TAIPEI = ZoneInfo("Asia/Taipei")
DATA_DIR = "data"
BARS_DIR = os.path.join(DATA_DIR, "bars5m")
BARS_DIR_TOP = os.path.join(DATA_DIR, "bars5m_top")
TOP_FILE = os.path.join(DATA_DIR, "top_universe.json")
STATUS_FILE = os.path.join(DATA_DIR, "backfill_status.json")
TRIED_FILE = os.path.join(DATA_DIR, "backfill_tried.json")   # {代號: [試過但永豐沒有完整資料的日子]}:停牌、還沒上市、冷門股根數不足,不再每晚重抓
RUN_FROM, RUN_TO = 13 * 60 + 35, 23 * 60 + 30   # 只在 13:35~23:30 跑(收盤後 intraday.yml 直接叫醒):額度午夜重算,不能吃到隔天盤中要用的
LAST_BAR = "13:20"          # 和 daytrade_lab.LAST_BAR 一樣:要有 13:20 那根才算完整的一天
MIN_BARS_DAY = 45           # 和 daytrade_lab.MIN_BARS_DAY 一樣
SOURCE = "Shioaji 1m→5m"


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _round_bar(b, with_vol=True):
    return [b["t"], round(b["o"], 4), round(b["h"], 4), round(b["l"], 4), round(b["c"], 4)] + ([int(b["v"])] if with_vol else [])


def watch_codes():
    import intraday
    return [c for c in intraday.WATCHLIST_NAMES if len(c) == 4 and c.isdigit() and not c.startswith("00")]


def split_days(kb):
    """永豐 1 分K → {日期: [[第幾分鐘, 開, 高, 低, 收, 量], ...]}。"""
    days = {}
    for ts, o, h, l, c, v in zip(*(getattr(kb, f, None) or [] for f in ("ts", "Open", "High", "Low", "Close", "Volume"))):
        wm = sjquote._wall_minute(ts)
        if wm and all(sjquote._num(x) for x in (o, h, l, c, v)) and c > 0:
            days.setdefault(wm[0], []).append([wm[1], float(o), float(h), float(l), float(c), float(v)])
    return {d: sorted(r) for d, r in days.items()}


def load_adds(folder):
    """補丁檔(folder/add/*.json.gz)合併成 {日期: {代號: entry}},檔名新的蓋掉舊的。壞掉的跳過(下次回補會重抓)。"""
    out = {}
    for p in sorted(glob.glob(os.path.join(folder, "add", "*.json.gz"))):
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                body = json.load(f)
        except (OSError, ValueError, EOFError) as e:
            print(f"[警告] 補丁 {p} 讀不到: {type(e).__name__}")
            continue
        for d, stocks in body.items():
            out.setdefault(d, {}).update(stocks)
    return out


class Archive:
    """一個資料夾的每日存檔,用到才讀、最後一次寫回。
    給 add_name 時,原本就有的日檔不重寫,新增的股票寫進 add/add_name.json.gz。"""

    def __init__(self, folder, idx, add_name=None):
        self.add_path = os.path.join(folder, "add", f"{add_name}.json.gz") if add_name else None
        self.adds = load_adds(folder) if add_name else {}
        self.old, self.new, self.new_dirty = set(), {}, False   # old:開跑前就有的日檔;new:這次要寫進補丁的
        self.folder, self.days, self.dirty, self.idx = folder, {}, set(), idx   # idx = {日期: 永豐加權指數 5 分K}
        self.saved, self.broken = 0, set()      # broken:讀不到的存檔(截斷的 gz),不覆蓋,留給人看

    def path(self, d):
        return os.path.join(self.folder, f"{d}.json.gz")

    def get(self, d):
        if d not in self.days:
            day = None
            if os.path.exists(self.path(d)):
                self.old.add(d)
                try:
                    with gzip.open(self.path(d), "rt", encoding="utf-8") as f:
                        day = json.load(f)
                except (OSError, ValueError, EOFError) as e:
                    print(f"[警告] {self.path(d)} 讀不到({type(e).__name__}),這天不寫,避免蓋掉原本的資料")
                    self.broken.add(d)
                    day = None
            self.days[d] = day or {"date": d, "source": SOURCE, "stocks": {}, "idx": []}
            self.days[d]["stocks"].update(self.adds.get(d, {}))
        return self.days[d]

    def is_sj(self, d, code):
        x = (self.get(d).get("stocks") or {}).get(code)
        return bool(x and x.get("s") == "sj")

    def put(self, d, code, entry):
        day = self.get(d)
        if d in self.broken:
            return
        day["stocks"][code] = entry
        if self.add_path and d in self.old:
            self.new.setdefault(d, {})[code] = entry
            self.new_dirty = True
            return
        if len(self.idx.get(d) or []) > len(day.get("idx") or []):   # 已經有的不蓋:永豐的大盤沒有正式收盤
            day["idx"] = [list(b) for b in self.idx[d]]
        if day.get("source") != SOURCE and not all(x.get("s") == "sj" for x in day["stocks"].values()):
            day["source"] = f"{SOURCE}(部分 Yahoo Finance 5m)"
        elif all(x.get("s") == "sj" for x in day["stocks"].values()):
            day["source"] = SOURCE
        self.dirty.add(d)

    def fix_idx_close(self, closes):
        """永豐的大盤 1 分K 停在 13:25 左右,沒有 13:30 收盤(2026-10-30 起 40 天,最多差 0.5%),用證交所的收盤校正最後一根。"""
        for d, c in closes.items():
            if not os.path.exists(self.path(d)):
                continue
            idx = self.get(d).get("idx")
            if d in self.broken or not idx or abs(idx[-1][4] - c) < 0.005:
                continue
            t, o, h, lo, _ = idx[-1]
            idx[-1] = [t, o, max(h, c), min(lo, c), c]
            self.dirty.add(d)

    def save(self):
        os.makedirs(self.folder, exist_ok=True)
        todo = [(self.path(d), self.days[d]) for d in sorted(self.dirty)]
        if self.new_dirty:
            os.makedirs(os.path.dirname(self.add_path), exist_ok=True)
            todo.append((self.add_path, self.new))
        for path, body in todo:
            with gzip.open(path + ".tmp", "wt", encoding="utf-8") as f:
                json.dump(body, f, separators=(",", ":"))
            os.replace(path + ".tmp", path)
        n = len(todo)
        self.saved += n
        self.dirty.clear()
        self.new_dirty = False
        return n


def official_index_close(now):
    """{日期: 加權指數正式收盤}:證交所這個月和上個月。抓不到就少幾天,下次再校正。"""
    out = {}
    for ym in tradingday.month_starts(now):
        try:
            j = tradingday._fetch_json(tradingday.FMTQIK.format(ym=ym))
            i = next(k for k, name in enumerate(j["fields"]) if "加權" in name)
            out.update({tradingday.parse_roc_date(r[0]): float(r[i].replace(",", "")) for r in j["data"]})
        except Exception as e:  # noqa: BLE001
            print(f"[警告] {ym} 大盤收盤抓不到: {type(e).__name__}")
    return out


def remaining_mb(api):
    try:
        u = api.usage()
        return round(u.remaining_bytes / 1e6, 1), round(u.limit_bytes / 1e6, 1)
    except Exception:  # noqa: BLE001
        return None, None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=380, help="往回補幾個日曆天")
    ap.add_argument("--max-seconds", type=float, default=3000)
    ap.add_argument("--min-remaining-mb", type=float, default=120)
    ap.add_argument("--any-time", action="store_true", help="不管時間限制(手動測試用)")
    a = ap.parse_args(argv)
    t0 = time.time()
    now = datetime.now(TAIPEI)
    hm = now.hour * 60 + now.minute
    weekend = now.weekday() >= 5                 # 週六日不開盤,當天額度沒人用,整天都能補
    if not a.any_time and not weekend and not RUN_FROM <= hm <= RUN_TO:
        print("平日只在 13:35~23:30 回補(資料額度午夜重算,不能用掉隔天盤中的額度),這次不跑")
        return 0
    api = sjquote._login()
    if api is None:
        print("沒有永豐金鑰或登入失敗,不補")
        return 1
    now = datetime.now(TAIPEI)
    end = now.strftime("%Y-%m-%d") if now.hour * 60 + now.minute >= 13 * 60 + 35 else (now - timedelta(days=1)).strftime("%Y-%m-%d")
    start = (now - timedelta(days=a.days)).strftime("%Y-%m-%d")
    watch = watch_codes()
    top = [c for c in (_load(TOP_FILE, {}).get("codes") or []) if c not in watch]
    # 加權指數:決定有哪些交易日,也給新的日檔用
    ix = next((k for k in api.Contracts.Indexs.TSE if k.code == "IX0001"), None)
    idx_days = split_days(api.kbars(ix, start=start, end=end)) if ix else {}
    end_label = sjquote.guess_end_label(idx_days) if idx_days else True
    trade_days = sorted(d for d, r in idx_days.items() if len(r) >= 200)
    if not trade_days:
        print("永豐沒有回傳加權指數 1 分K,不補")
        return 1
    idx5 = {d: [_round_bar(b, False) for b in sjquote.to_5m(idx_days[d], end_label)] for d in trade_days}
    arch = {"watch": Archive(BARS_DIR, idx5), "top": Archive(BARS_DIR_TOP, idx5, now.strftime("%Y-%m-%d-%H%M%S"))}
    print(f"期間 {trade_days[0]} ~ {trade_days[-1]},{len(trade_days)} 個交易日;自選股 {len(watch)} 檔、前 200 大 {len(top)} 檔")

    tried = {c: set(v) for c, v in _load(TRIED_FILE, {}).items()}
    done, skipped, stop, n_days = 0, 0, None, 0
    for i, code in enumerate(watch + top):
        ar = arch["watch" if code in watch else "top"]
        need = [d for d in trade_days[1:] if not ar.is_sj(d, code) and d not in tried.get(code, ())]
        if not need:
            skipped += 1
            continue
        if time.time() - t0 > a.max_seconds:
            stop = f"超過 {a.max_seconds:.0f} 秒"
            break
        if True:                                       # 每檔都看額度(一檔一年約 2~3MB,每 10 檔才看會超用)
            rem, _lim = remaining_mb(api)
            if rem is not None and rem < a.min_remaining_mb:
                stop = f"今天的永豐資料額度只剩 {rem} MB"
                break
        k = sjquote._contract(api, code)
        if k is None:
            continue
        s0 = trade_days[max(0, trade_days.index(need[0]) - 1)]      # 多抓前一天,才有「前一日收盤」
        try:
            days = split_days(api.kbars(k, start=s0, end=need[-1]))
        except Exception as e:  # noqa: BLE001  單檔失敗跳過,明天再補
            print(f"{code} 1 分K 失敗: {type(e).__name__}: {str(e)[:100]}")
            time.sleep(1)
            continue
        el = sjquote.guess_end_label(days) if days else end_label
        prev_d, prev_c = None, None
        for d in sorted(days):
            bars = sjquote.to_5m(days[d], el)
            close = days[d][-1][4]
            if d in need and prev_c and len(bars) >= MIN_BARS_DAY and bars[-1]["t"] >= LAST_BAR:
                for b in bars:
                    b["v"] *= 1000                          # 張 → 股(和 Yahoo 存檔同單位)
                ar.put(d, code, {"pd": prev_d, "pc": prev_c, "b": [_round_bar(b) for b in bars], "s": "sj"})
                n_days += 1
            prev_d, prev_c = d, close
        # 這次查過、永豐沒有完整資料的日子(停牌、還沒上市、根數不足)記下來,之後不再整段重抓
        got = {d for d in need if ar.is_sj(d, code)}
        miss = [d for d in need if d not in got and d < end and d not in ar.broken]
        if miss:
            tried.setdefault(code, set()).update(miss)
        done += 1
        time.sleep(sjquote.KBAR_GAP)
        if done % 40 == 0:
            for x in arch.values():
                x.save()
            print(f"…{done} 檔({time.time() - t0:.0f} 秒)")
    arch["watch"].fix_idx_close(official_index_close(now))   # 回測只讀自選股那份的大盤;今天的還沒公布就等下次跑
    for x in arch.values():
        x.save()
    saved = sum(x.saved for x in arch.values())
    os.makedirs(os.path.dirname(TRIED_FILE) or ".", exist_ok=True)
    with open(TRIED_FILE, "w", encoding="utf-8") as f:
        json.dump({c: sorted(v) for c, v in sorted(tried.items())}, f, separators=(",", ":"))
    rem, lim = remaining_mb(api)
    status = {"as_of": now.isoformat(timespec="seconds"), "window": [trade_days[0], trade_days[-1]], "trade_days": len(trade_days),
              "codes_total": len(watch) + len(top), "codes_done_now": done, "codes_already": skipped, "stock_days_now": n_days,
              "files_saved": saved, "stopped": stop, "remaining_mb": rem, "limit_mb": lim, "seconds": round(time.time() - t0)}
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=1)
    print(json.dumps(status, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
