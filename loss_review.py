#!/usr/bin/env python3
"""虧損日自動檢討(papertrade.py 最後呼叫):三個模擬帳戶哪天虧錢,就把每筆虧損照固定原因歸類,並累計「有這個情況」和「沒有」差多少。
輸出 data/loss_review.json。只列出待驗證的調整,不會改任何規則:每虧一天就改一次只是追著雜訊跑。
要採用某個調整,得另外寫死規則、從新的日期往前驗證(做法同 papertrade.py 的嚴格組)。
用法: python loss_review.py"""
import json
import os

FILE = os.path.join("data", "loss_review.json")
MIN_N, MIN_DAYS = 30, 20      # 有和沒有這個情況各要 30 筆、跨 20 個交易日,才拿來比
# 代號: (說明, 可以試的調整, 是不是進場前就看得到)
CAUSES = {
    "early": ("開盤 10 分鐘內就進場", "09:15 後才進場（嚴格組驗證中）", True),
    "tight": ("停損比一根 K 棒的震動還近", "停損放到正常震動外，張數跟著減少（嚴格組驗證中）", True),
    "against": ("跟大盤反方向", "只順著大盤方向做", True),
    "cost": ("方向對，但賺的不夠付費稅", "停利太近的不做", False),
    "shake": ("停損出場後，又走到停利", "停損放到正常震動外，張數跟著減少（嚴格組驗證中）", False),
}


def _mins(t):
    return int(t[:2]) * 60 + int(t[3:5])


def causes(t, bars, mood):
    """一筆交易符合哪些情況。進場前的情況只用進場當下已經收完的 K 棒和大盤分數。"""
    out, now, sg = [], _mins(t["t"]), t["side"]
    if now < 550:
        out.append("early")
    done = [b for b in bars if _mins(b[0]) + 5 <= now][-6:]
    if len(done) >= 3 and abs(t["entry"] - t["stop"]) < sum(b[2] - b[3] for b in done) / len(done):
        out.append("tight")
    m = [s for at, s in mood if _mins(at) <= now and s is not None]
    if m and abs(m[-1]) >= 20 and m[-1] * sg < 0:
        out.append("against")
    if t["net"] < 0 and (t["exit"] - t["entry"]) * sg > 0:
        out.append("cost")
    tg = t.get("target")
    if t["net"] < 0 and t["why"] == "停損" and tg is not None and (tg - t["entry"]) * sg > 0 \
            and any((b[2] >= tg) if sg > 0 else (b[3] <= tg) for b in bars if _mins(b[0]) > _mins(t["exit_t"])):
        out.append("shake")
    return out


def review(acct, load_day):
    """load_day(日期) -> ({代號: K 棒}, 大盤分數)。"""
    days, rows = {}, []
    for d in acct.get("days") or []:
        if not d["trades"]:
            continue
        bars, mood = load_day(d["date"])
        tagged = [(t, causes(t, bars.get(t["code"]) or [], mood)) for t in d["trades"]]
        rows += [(d["date"], t["net"], cs) for t, cs in tagged]
        if d["net"] < 0:
            lost = [(t, cs) for t, cs in tagged if t["net"] < 0]
            n = {k: sum(k in cs for _, cs in lost) for k in CAUSES}
            n["wrong"] = sum(not cs for _, cs in lost)
            days[d["date"]] = {"net": d["net"], "lost": len(lost), "why": {k: v for k, v in n.items() if v}}
    losers = sum(net < 0 for _, net, _ in rows)
    total = []
    for k, (name, fix, before) in CAUSES.items():
        a, b = [r for r in rows if k in r[2]], [r for r in rows if k not in r[2]]
        avg = lambda xs: round(sum(x[1] for x in xs) / len(xs)) if xs else None
        r = {"k": k, "name": name, "fix": fix, "n": len(a), "lost": sum(x[1] < 0 for x in a)}
        enough = len({x[0] for x in rows}) >= MIN_DAYS
        if before:                                     # 進場前就知道:有和沒有比平均,才分得出是不是真的原因
            r.update(avg=avg(a), other=avg(b))
            r["state"] = "樣本太少" if not enough or min(len(a), len(b)) < MIN_N else "待驗證" if r["avg"] < r["other"] else "看不出影響"
        else:                                          # 事後才知道的只能看占虧損幾成
            r["state"] = "樣本太少" if not enough or losers < MIN_N else "待驗證" if r["lost"] * 5 >= losers else "不常見"
        total.append(r)
    return {"trades": len(rows), "losers": losers, "days": days, "total": total}


def main():
    import papertrade as P
    adds, cache = P.load_adds(os.path.join("data", "bars5m_top")), {}

    def load_day(day):
        if day not in cache:
            with open(os.path.join("data", "team", f"{day}.json"), encoding="utf-8") as f:
                cache[day] = (P._bars(day, adds), json.load(f).get("mood") or [])
        return cache[day]

    out = {}
    for k, path in (("base", P.OUT), ("rules", P.RULES_OUT), ("strict", P.STRICT_OUT)):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                out[k] = review(json.load(f), load_day)
    P._save(FILE, out)
    for k, r in out.items():
        print(f"== 檢討 {k}: {r['trades']} 筆,虧 {r['losers']} 筆,虧損日 {len(r['days'])} 天")
        for x in r["total"]:
            print(f"  {x['name']}: {x['n']} 筆,平均 {x.get('avg')},其他 {x.get('other')},{x['state']}")


if __name__ == "__main__":
    main()
