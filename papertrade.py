#!/usr/bin/env python3
"""
每日模擬交易(紙上帳戶,不下單):本金 10 萬、當沖額度 90 萬,照自選股觀測員的推薦真的「做」一遍,看累積是賺是賠。

規則(全部是推薦當下就知道的事,不偷看後面走勢):
- 每檔取「第一次沒有警示」的那一輪(vc 是 ok 或 na、有方向);有警示(warn)、硬限制(bad)的輪次不做。
- 依出現時間先到先做,同一檔一天只做一次;每筆最多 30 萬(至少 1 張),當天進場金額合計不超過 90 萬。
- 出場照那一輪系統給的停損、停利:進場那根 5 分K 之後逐根檢查,同一根兩個都碰到算停損(保守);
  碰到就用停損/停利價成交(shortcut: 不算跳空滑價,急漲急跌時實際會更差);都沒碰到就用 13:25 那根收盤出場。停利在錯的一邊(例如貼漲停)就不設停利。
- 損益用 journal.costs(手續費 2.8 折、無條件捨去、當沖稅 0.15%)。
資料:data/team/日期.json(推薦)、data/bars5m(_top)/日期.json.gz(永豐 5 分K)。輸出 data/papertrade.json。

第二個帳戶「規則組」(data/papertrade_rules.json,2026-12-22 起只往前跑,不回補):
  2026-12-21 盤點前 27 天發現,只做「第一次推薦時就有回測規則觸發」的那一輪(有硬限制 bad 才不做)明顯比現行好,
  但那是看過同一批資料挑出來的,所以另開帳戶從新資料驗證,現行帳戶保留當對照組。其他規則(額度、出場、成本)完全一樣。

第三個帳戶「嚴格組」(data/papertrade_strict.json,STRICT_START 起只往前跑,不回補、不放往回試算的損益):
  2026-12-22 盤點發現現行帳戶的虧損集中在 09:10 前進場、停損比一根 K 棒的震幅還小、做多、槓桿太高。
  那是看過 12/22 以前的資料得到的,所以規則先寫死再用新資料驗證。中途不改參數;要改就重新起算。
  - 訊號:自選股觀測員 09:15~12:30「新出現或新轉成」沒有警示的做空(hist 只在結論改變時才記),每檔一天一次。12:30 和經典版風控的最晚進場一致。
  - 進場:訊號之後下一根 5 分K 的開盤價,往不利方向差 1 檔;從那一根就開始檢查停損。
  - 停損:訊號前已收完的最近 6 根 5 分K 平均振幅 × 1.5(一根正常的 K 棒掃不到),至少 1%(再小成本就吃掉四分之一)。停損在漲停外面就不做。
  - 停利:沿用系統當時給的;進場價已經越過就不做。扣掉費稅和滑價後「賺的比賠的少」(賺賠比 < 1)也不做。都沒碰到用 13:20 那根收盤出場。
  - 不做金融股(和首頁一樣,波動太小)。
  - 成交:停損取停損價和該根開盤較差的,再差 1 檔;整根鎖漲停買不回來,延到打開那根,整天沒開就用收盤價並標「鎖漲停」。
  - 風控:每筆最多虧當天本金 1%(含費稅滑價);進場時「已出場的虧損 + 未平倉的風險 + 這筆」不超過 3%。連 1 張都超過就不做。
  - 期中(滿 60 個交易日):虧錢而且以天計的 t <= -1 就淘汰,否則繼續。60 天太短,好策略也多半過不了 t >= 2,所以不在這裡定案。
  - 結案(滿 120 個交易日):賺錢而且 t >= 2 算有用;沒賺錢就淘汰;賺錢但 t 不到 2 只能說「還不能證明」。

用法: python papertrade.py
"""

import glob
import gzip
import json
import math
import os
import statistics

import journal
from sj_backfill import load_adds

START = "2026-11-13"
CAPITAL = 100_000
LIMIT = 900_000
PER_TRADE = 300_000
RULES_START = "2026-12-22"
OUT = os.path.join("data", "papertrade.json")
RULES_OUT = os.path.join("data", "papertrade_rules.json")

STRICT_START = "2026-12-24"
STRICT_OUT = os.path.join("data", "papertrade_strict.json")
STRICT = {"from": "09:15", "to": "12:30", "bars": 6, "min_bars": 3, "range_x": 1.5, "min_stop_pct": 1.0, "exit": "13:20",
          "risk_pct": 1.0, "day_pct": 3.0, "min_rr": 1.0,
          "mid_days": 60, "mid_t": -1.0, "goal_days": 120, "goal_t": 2.0}


def _mins(t):
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def _bars(day, adds):
    out = {}
    for d in ("bars5m_top", "bars5m"):   # 自選股那份優先
        p = os.path.join("data", d, f"{day}.json.gz")
        if os.path.exists(p):
            with gzip.open(p, "rt", encoding="utf-8") as f:
                out.update({k: v["b"] for k, v in (json.load(f).get("stocks") or {}).items()})
        if d == "bars5m_top" and out:
            out.update({k: v["b"] for k, v in adds.get(day, {}).items()})
    return out


def candidates(picks, rules=False):
    """每檔第一個可做的輪次,依時間排序。rules=True:只看第一輪(first 和 hist[0] 同一輪),要有 rule 觸發、不是 bad。"""
    out = []
    for code, p in picks.items():
        rounds = [p["first"]] if rules else (p.get("hist") or [p["first"]])
        for h in rounds:
            pl = h.get("plan") or {}
            good = (p["first"].get("rule") and h.get("vc") != "bad") if rules else h.get("vc") in ("ok", "na")
            if good and h.get("side") in (1, -1) and pl.get("stop"):
                out.append({"code": code, "name": p.get("name", ""), "t": h["t"], "side": h["side"],
                            "entry": h["price"], "stop": pl["stop"], "target": pl.get("target"),
                            "rule": p["first"].get("rule") if rules else None})
                break
    return sorted(out, key=lambda c: (c["t"], c["code"]))


def simulate(c, bars):
    """回傳 (出場價, 出場時間, 原因);沒有進場後的 K 棒回傳 None。"""
    side, stop, tgt = c["side"], c["stop"], c["target"]
    if tgt is not None and (tgt - c["entry"]) * side <= 0:
        tgt = None
    start = _mins(c["t"]) // 5 * 5 + 5   # 跳過進場那一根(那根裡進場前的高低點不能用)
    after = [b for b in bars if _mins(b[0]) >= start]
    if not after:
        return None
    for t, _o, h, l, _c, _v in after:
        if side == 1:
            if l <= stop:
                return stop, t, "停損"
            if tgt is not None and h >= tgt:
                return tgt, t, "停利"
        else:
            if h >= stop:
                return stop, t, "停損"
            if tgt is not None and l <= tgt:
                return tgt, t, "停利"
    return after[-1][4], after[-1][0], "收盤"


def run_day(day, picks, bars, rules=False):
    used, trades, seen = 0, [], set()
    for c in candidates(picks, rules):
        code = c["code"].split("#")[0]
        if code in seen or code not in bars:
            continue
        lot_value = c["entry"] * 1000
        lots = max(1, int(PER_TRADE // lot_value))
        if used + lots * lot_value > LIMIT:
            continue
        res = simulate(c, bars[code])
        if not res:
            continue
        seen.add(code)
        used += lots * lot_value
        exit_, exit_t, why = res
        gross, fee, tax, net = journal.costs("long" if c["side"] == 1 else "short", c["entry"], exit_, lots * 1000)
        trades.append({**c, "code": code, "lots": lots, "exit": exit_, "exit_t": exit_t, "why": why,
                       "fee": fee + tax, "net": net})
    return {"date": day, "used": round(used), "trades": trades, "net": sum(t["net"] for t in trades)}


def build(rules=False):
    start = RULES_START if rules else START
    days, equity, adds = [], CAPITAL, load_adds(os.path.join("data", "bars5m_top"))
    for f in sorted(glob.glob(os.path.join("data", "team", "20*-*-*.json"))):
        day = os.path.basename(f)[:10]
        with open(f, encoding="utf-8") as fh:
            team = json.load(fh)
        if day < start or not team.get("closed"):
            continue
        bars = _bars(day, adds)
        if not bars:
            continue
        d = run_day(day, team.get("picks") or {}, bars, rules)
        equity += d["net"]
        d["equity"] = equity
        days.append(d)
    n = [t for d in days for t in d["trades"]]
    return {"capital": CAPITAL, "limit": LIMIT, "per_trade": PER_TRADE, "start": start, "kind": "rules" if rules else "base", "equity": equity,
            "net": equity - CAPITAL, "trades": len(n), "wins": sum(t["net"] > 0 for t in n), "days": days}


# ---------- 嚴格組(規則見檔頭;和上面兩個帳戶分開寫,不共用進出場,免得改到舊帳戶的數字) ----------

def strict_signals(picks):
    """每檔第一次在時段內新出現的「沒有警示的做空」,依時間排序。金融股不做。"""
    from intraday import WATCH_GROUPS
    out = []
    for code, p in picks.items():
        if code.split("#")[0] in WATCH_GROUPS["金融"]:
            continue
        h = next((h for h in p.get("hist") or [] if h.get("side") == -1 and h.get("vc") in ("ok", "na")
                  and STRICT["from"] <= h["t"] <= STRICT["to"]), None)
        if h:
            out.append({"code": code, "name": p.get("name", ""), "t": h["t"], "side": -1, "target": (h.get("plan") or {}).get("target")})
    return sorted(out, key=lambda c: (c["t"], c["code"]))


def strict_plan(c, bars, prev_close):
    """用訊號當下看得到的資料定出進場、停損。回傳 (計畫, None) 或 (None, 不做的原因)。"""
    from team import tick_of
    now = _mins(c["t"])
    done = [b for b in bars if _mins(b[0]) + 5 <= now][-STRICT["bars"]:]
    after = [b for b in bars if _mins(b[0]) > now and b[0] < STRICT["exit"]]
    if len(done) < STRICT["min_bars"] or not after or not prev_close:
        return None, "資料不足"
    first, tick = after[0], tick_of(c["code"], after[0][1])
    up = prev_close * 1.1
    up = round(math.floor(up / tick_of(c["code"], up) + 1e-9) * tick_of(c["code"], up), 2)
    entry = round(first[1] - tick, 2)
    if first[2] == first[3] and abs(first[4] / prev_close - 1) > 0.09:
        return None, "鎖漲跌停"
    dist = max(sum(b[2] - b[3] for b in done) / len(done) * STRICT["range_x"], entry * STRICT["min_stop_pct"] / 100)
    st = tick_of(c["code"], entry + dist)
    stop = round(math.ceil((entry + dist) / st - 1e-9) * st, 2)
    if stop >= up:
        return None, "停損在漲停外"
    if c["target"] is not None and c["target"] >= entry:
        return None, "已錯過"
    risk = -journal.costs("short", entry, round(stop + st, 2), 1000)[3]
    if c["target"] is None:
        return None, "沒有停利"
    gain = journal.costs("short", entry, c["target"], 1000)[3]
    if gain < risk * STRICT["min_rr"]:
        return None, "賺賠比不到 1"
    return {**c, "entry": entry, "entry_t": first[0], "stop": stop, "up": up, "risk1": risk}, None


def strict_exit(p, bars):
    """回傳 (出場價, 出場那根的時間, 原因)。同一根停損停利都碰到算停損。"""
    from team import tick_of
    worse = lambda px: min(p["up"], round(px + tick_of(p["code"], px), 2))
    waiting, last = None, None
    for t, o, h, l, cl, *_ in bars:
        if t < p["entry_t"]:
            continue
        last = (t, cl)
        locked = h == l and h >= p["up"]
        if waiting is None and h >= p["stop"]:
            waiting = "停損"
            px = max(p["stop"], o)
        elif waiting is None and p["target"] is not None and l <= p["target"]:
            return p["target"], t, "停利"
        elif waiting is None and t >= STRICT["exit"]:
            waiting, px = "收盤", cl
        elif waiting:
            px = max(o, p["stop"]) if waiting == "停損" else o      # 前一根鎖住沒買到,這根開盤補
        if waiting and not locked:
            return worse(px), t, waiting
    return last[1], last[0], "鎖漲停" if waiting else "收盤"


def strict_day(day, picks, bars, prev, equity):
    trades, skip, used = [], {}, 0
    for c in strict_signals(picks):
        code = c["code"].split("#")[0]
        if any(t["code"] == code for t in trades):
            continue
        p, why = strict_plan({**c, "code": code}, bars.get(code) or [], prev.get(code))
        if p:
            now = _mins(p["entry_t"])
            shut = [t for t in trades if _mins(t["exit_t"]) + 5 <= now]           # 只算進場當下已經知道結果的
            open_risk = sum(t["risk"] for t in trades if t not in shut)
            left = equity * STRICT["day_pct"] / 100 - max(0, -sum(t["net"] for t in shut)) - open_risk
            one = equity * STRICT["risk_pct"] / 100
            lots = int(min(one, left) // p["risk1"])
            if lots < 1:
                why = "1 張就超過 1%" if p["risk1"] > one else "當天風險用完"
            elif used + lots * 1000 * p["entry"] > LIMIT:
                why = "額度用完"
        if why:
            skip[why] = skip.get(why, 0) + 1
            continue
        px, t, reason = strict_exit(p, bars[code])
        _, fee, tax, net = journal.costs("short", p["entry"], px, lots * 1000)
        used += lots * 1000 * p["entry"]
        trades.append({"code": code, "name": p["name"], "t": p["entry_t"], "sig_t": p["t"], "side": -1, "entry": p["entry"], "stop": p["stop"],
                       "target": p["target"], "rule": None, "lots": lots, "risk": p["risk1"] * lots, "exit": px, "exit_t": t, "why": reason,
                       "fee": fee + tax, "net": net})
    return {"date": day, "used": round(used), "trades": trades, "skip": skip, "net": sum(t["net"] for t in trades)}


def _prev_closes(day, adds):
    out = {c: v.get("pc") for c, v in adds.get(day, {}).items()}
    for d in ("bars5m_top", "bars5m"):
        p = os.path.join("data", d, f"{day}.json.gz")
        if os.path.exists(p):
            with gzip.open(p, "rt", encoding="utf-8") as f:
                out.update({k: v.get("pc") for k, v in (json.load(f).get("stocks") or {}).items()})
    return out


def day_t(nets):
    sd = statistics.stdev(nets) if len(nets) > 1 else 0
    return round(statistics.mean(nets) / (sd / math.sqrt(len(nets))), 2) if sd else None


def strict_state(nets):
    """照檔頭寫死的期中、結案標準判定。每個關卡只看剛好滿那幾天的結果,之後的天數不能翻案。"""
    mid, end = nets[:STRICT["mid_days"]], nets[:STRICT["goal_days"]]
    if len(mid) == STRICT["mid_days"] and sum(mid) < 0 and (day_t(mid) or 0) <= STRICT["mid_t"]:
        return "淘汰"
    if len(end) < STRICT["goal_days"]:
        return "驗證中"
    if sum(end) <= 0:
        return "淘汰"
    return "有用" if (day_t(end) or 0) >= STRICT["goal_t"] else "還不能證明"


def build_strict(start=STRICT_START):
    days, equity, adds = [], CAPITAL, load_adds(os.path.join("data", "bars5m_top"))
    for f in sorted(glob.glob(os.path.join("data", "team", "20*-*-*.json"))):
        day = os.path.basename(f)[:10]
        if day < start:
            continue
        with open(f, encoding="utf-8") as fh:
            team = json.load(fh)
        bars = _bars(day, adds) if team.get("closed") else None
        if not bars:
            continue
        d = strict_day(day, team.get("picks") or {}, bars, _prev_closes(day, adds), equity)
        equity += d["net"]
        d["equity"] = equity
        days.append(d)
    n, nets = [t for d in days for t in d["trades"]], [d["net"] for d in days]
    return {"capital": CAPITAL, "limit": LIMIT, "per_trade": None, "start": start, "kind": "strict", "rules": STRICT, "equity": equity,
            "net": equity - CAPITAL, "trades": len(n), "wins": sum(t["net"] > 0 for t in n),
            "t": day_t(nets), "state": strict_state(nets), "days": days}


def _save(out, r):
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(r, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, out)


if __name__ == "__main__":
    for rules, out in ((False, OUT), (True, RULES_OUT)):
        r = build(rules)
        _save(out, r)
        print("== 規則組" if rules else "== 現行")
        for d in r["days"]:
            print(f"{d['date']} 筆數 {len(d['trades']):2d} 用額度 {d['used']:>7,} 損益 {d['net']:>+8,} 帳戶 {d['equity']:>9,}")
        print(f"合計 {r['trades']} 筆,賺 {r['wins']} 筆,累積 {r['net']:+,} 元")
    try:            # 新帳戶出錯不能擋到前兩個帳戶和 5 分K 存檔
        r = build_strict()
        _save(STRICT_OUT, r)
        print(f"== 嚴格組\n{len(r['days'])} 天,{r['trades']} 筆,累積 {r['net']:+,} 元")
    except Exception as e:  # noqa: BLE001
        print(f"[警告] 嚴格組沒算出來: {type(e).__name__}: {e}")
    try:
        import loss_review
        loss_review.main()
    except Exception as e:  # noqa: BLE001
        print(f"[警告] 虧損檢討沒算出來: {type(e).__name__}: {e}")
