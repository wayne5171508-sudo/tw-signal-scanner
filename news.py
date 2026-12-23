#!/usr/bin/env python3
"""
爆量雷達 - 新聞分析員:公開資訊觀測站「重大訊息」(盤中 intraday.py 每 15 分鐘、收盤後 bear_signals.py 各抓一次)

來源是證交所 / 櫃買中心 OpenAPI 的官方重大訊息(上市 t187ap04_L、上櫃 mopsfin_t187ap04_O)。
這兩個來源盤中只給「前一個交易日」的公告(2026-12-22 實測),當天的新公告看不到。每次抓到的都併進 data/news.json,保留最近 KEEP_DAYS 天,才看得到前幾天的消息。
只留自選股;依主旨關鍵字粗分類,方便網頁標示事件風險。不是新聞解讀,也不是買賣建議。
"""

import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests

LIVE_FILE = os.path.join("data", "news_live.json")     # 全市場、當天即時;只給全市場名單和首頁用,自選股觀測員照舊(不動評估中的模擬帳戶)
LIVE_URL = "https://mops.twse.com.tw/mops/api/home_page/t05sr01_1"   # 公開資訊觀測站「即時重大訊息」,一次給全市場當天的
LIVE_REFRESH_MIN = 5
NEWS_FILE = os.path.join("data", "news.json")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; personal-trading-dashboard/1.0)", "Accept": "application/json"}
SOURCES = (("https://openapi.twse.com.tw/v1/opendata/t187ap04_L", "公司代號"),
           ("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O", "SecuritiesCompanyCode"))
KEEP_DAYS = 7
REFRESH_MIN = 15
CATEGORIES = (   # 依序比對,第一個符合的就是分類
    ("財報營收", ("財務報告", "財報", "營收", "自結", "獲利", "盈餘", "損益")),
    ("重大交易", ("處分", "取得", "併購", "收購", "合併", "出售", "投資", "簽訂", "合約", "訂單", "背書", "資金貸與")),
    ("股利增減資", ("股利", "配息", "除權", "除息", "增資", "減資", "庫藏股", "可轉換公司債", "私募")),
    ("澄清報導", ("澄清", "媒體報導", "報載", "說明")),
    ("董事會/人事", ("董事會", "股東會", "董事", "經理人", "總經理", "財務主管", "會計主管", "發言人")),
)


def roc_to_iso(s):
    digits = re.sub(r"\D", "", str(s or ""))
    if len(digits) == 7:
        return f"{int(digits[:3]) + 1911}-{digits[3:5]}-{digits[5:]}"
    if len(digits) == 8 and digits.startswith("20"):
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
    return None


def categorize(title):
    for name, keys in CATEGORIES:
        if any(k in title for k in keys):
            return name
    return "其他"


def normalize(row, code_key):
    """官方欄位名稱有時帶空白(例如「主旨 」),先去掉空白再取值。"""
    r = {str(k).strip(): v for k, v in row.items()}
    code = str(r.get(code_key) or "").strip()
    title = re.sub(r"\s+", " ", str(r.get("主旨") or "")).strip()
    t = re.sub(r"\D", "", str(r.get("發言時間") or "")).zfill(6)
    date = roc_to_iso(r.get("發言日期"))
    if not (code and title and date):
        return None
    return {"code": code, "name": str(r.get("公司名稱") or r.get("CompanyName") or "").strip(), "date": date,
            "time": f"{t[:2]}:{t[2:4]}", "title": title[:120], "clause": str(r.get("符合條款") or "").strip(),
            "cat": categorize(title)}


def merge(existing, new_items, codes, today):
    """去重(代號+日期+時間+主旨)、只留自選股與最近 KEEP_DAYS 天,新的在前。"""
    keep_from = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    seen, out = set(), []
    for it in list(new_items) + list(existing):
        if not it or it["code"] not in codes or it["date"] < keep_from:
            continue
        key = (it["code"], it["date"], it["time"], it["title"])
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    out.sort(key=lambda x: (x["date"], x["time"]), reverse=True)
    return out


def update_news(codes, now, load, write, force=False):
    """每 REFRESH_MIN 分鐘最多抓一次。load/write 由呼叫端提供(沿用 intraday 的安全讀寫)。回傳整份 news 資料。"""
    cur = load(NEWS_FILE, {}) or {}
    try:
        last = datetime.fromisoformat(cur.get("updated")) if cur.get("updated") else None
    except ValueError:
        last = None
    if not force and last and (now - last).total_seconds() < REFRESH_MIN * 60:
        return cur
    def fetch(src):
        url, ck = src
        name = url.rsplit("/", 1)[-1]
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
            r.raise_for_status()
            rows = r.json() if isinstance(r.json(), list) else []
            return name, "ok", [normalize(x, ck) for x in rows]
        except Exception as e:  # noqa: BLE001  單一來源失敗不影響其他
            print(f"[警告] 重大訊息 {name} 失敗: {type(e).__name__}")
            return name, "fail", []

    with ThreadPoolExecutor(max_workers=len(SOURCES)) as ex:      # 兩邊同時抓,慢的時候只等一份
        got = list(ex.map(fetch, SOURCES))                        # 順序跟 SOURCES 一樣
    new, status = [x for _, _, rows in got for x in rows], {name: st for name, st, _ in got}
    items = merge(cur.get("items") or [], [x for x in new if x], set(codes), now.strftime("%Y-%m-%d"))
    out = {"updated": now.isoformat(timespec="seconds"), "status": status, "keep_days": KEEP_DAYS, "items": items,
           "source": "公開資訊觀測站重大訊息(證交所/櫃買 OpenAPI)"}
    write(NEWS_FILE, out, indent=1)
    return out


def _live_rows(payload):
    """觀測站即時重大訊息 → [{code, date, time, title, cat}]。格式不對就丟例外,不能把「沒抓到」當成「沒有公告」。"""
    if payload.get("code") != 200:
        raise ValueError(f"code={payload.get('code')}")
    out = []
    for r in payload["result"]["data"]:
        title = re.sub(r"\s+", " ", r["subject"]).strip()
        out.append({"code": str(r["companyId"]).strip(), "date": roc_to_iso(r["date"]), "time": r["time"][:5], "title": title[:80], "cat": categorize(title)})
    return out


def update_live(now, load, write):
    """全市場「昨天 13:30 收盤後到現在」的公告。每 LIVE_REFRESH_MIN 分鐘最多抓一次。
    updated 只在即時來源成功時往前走,網頁靠它判斷查得夠不夠新;失敗就留著舊的。"""
    today = now.strftime("%Y-%m-%d")
    cur = load(LIVE_FILE, {}) or {}
    cur = cur if cur.get("date") == today else {"date": today, "tried": None, "updated": None, "prev_ok": False, "prev": [], "items": []}
    if cur["tried"] and (now - datetime.fromisoformat(cur["tried"])).total_seconds() < LIVE_REFRESH_MIN * 60:
        return cur
    cur["tried"] = now.isoformat(timespec="seconds")      # 失敗也等 5 分鐘,連不上時不會每輪都卡
    if not cur["prev_ok"]:            # 前一個交易日收盤後的,一天抓成功一次就好
        try:
            rows = []
            for url, ck in SOURCES:
                r = requests.get(url, headers=HEADERS, timeout=5)
                r.raise_for_status()
                rows += [x for x in (normalize(y, ck) for y in r.json()) if x]
            last = max((x["date"] for x in rows if x["date"] < today), default=None)
            cur["prev"] = [{k: x[k] for k in ("code", "date", "time", "title", "cat")} for x in rows
                           if last and x["date"] >= last and (x["date"] > last or x["time"] >= "13:30")]
            cur["prev_ok"] = True
        except Exception as e:  # noqa: BLE001
            print(f"[警告] 前一日重大訊息失敗: {type(e).__name__}")
    try:
        r = requests.post(LIVE_URL, json={"count": 0, "marketKind": ""}, headers=HEADERS, timeout=5)
        r.raise_for_status()
        cur["items"], cur["updated"] = _live_rows(r.json()), now.isoformat(timespec="seconds")
    except Exception as e:  # noqa: BLE001
        print(f"[警告] 即時重大訊息失敗: {type(e).__name__}: {str(e)[:80]}")
    write(LIVE_FILE, cur)
    return cur


def recent_for(news, code, today, days=2):
    """某檔最近 days 天(含今天)的重大訊息,最多 3 則。"""
    since = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    return [x for x in (news or {}).get("items") or [] if x["code"] == code and x["date"] >= since][:3]
