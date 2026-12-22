#!/usr/bin/env python3
"""
爆量雷達 - 收盤後籌碼掃描 (real-code 版本)

直接呼叫台灣證交所(TWSE)官方 JSON API 抓資料,取代原本靠 Claude 的 WebFetch
(小模型讀網頁摘要)去讀大表格的做法 —— 那個做法在資料筆數大時會不穩定漏行,
這支程式用真正的 JSON 解析,不會有這個問題。

這支程式只負責「抓資料 + 算數字」,輸出一份乾淨的 JSON。
新聞面查核、多空判讀文字撰寫、寫入 Artifact 資料庫、推播通知,
還是交給 Claude 的排程去做(那些需要語言理解,程式做不到)。

v11.2新增(阿文以「資深當沖分析師」角度複核後要求補上):
- 族群效應(sector_cluster)、損益平衡提醒(cost_breakeven_tag)、振幅(amplitude_tag)、
  開盤缺口(gap_tag):這些原本v9版本就有,改寫成Python時漏掉了,這次補回來。
- 大盤環境(market_regime):用當天加權指數漲跌幅判斷多頭/空頭/盤整,個股訊號要對照大盤環境看。
- 漲停可執行性(limit_up_locked):標記今天收在漲停附近、實際上可能買不到的股票,避免推薦追不到的標的。
- 戰績追蹤(track_record):每次執行都會回頭檢查「前一個交易日」標記過的focus_stocks/surge_watch,
  抓它們今天實際的開高低收,算出隔日報酬,累積寫進 data/track_record.json,並算出滾動勝率跟平均報酬,
  放進 track_record_stats。這是為了讓這套規則式評分未來有真實數據可以驗證,不是憑感覺信任它。

用法:
    python scan.py > output.json

需要的套件:見 requirements.txt
"""

import glob
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

import diag

TAIPEI = ZoneInfo("Asia/Taipei")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; personal-trading-dashboard/1.0)"}
TIMEOUT = 20
DATA_DIR = "data"
TRACK_RECORD_FILE = os.path.join(DATA_DIR, "track_record.json")
TWSE_GAP = 0.4          # 連續打證交所至少間隔這麼多秒
TWSE_TRIES = 3          # 失敗後指數退避再試
TWSE_STATS = {"attempts": 0, "retries": 0, "failures": 0}
_last_twse_at = 0.0


# ---------- 基本工具 ----------

def taipei_now():
    return datetime.now(TAIPEI)


def is_plain_stock_code(code):
    """4碼純數字、不是00開頭(排除ETF/權證常見前綴)"""
    return isinstance(code, str) and len(code) == 4 and code.isdigit() and not code.startswith("00")


def clean_number(s):
    """把 '1,234' / '=\"1234\"' / '+12' 這類字串轉成 int/float,轉不了回傳 None"""
    if s is None:
        return None
    s = str(s).strip().strip('="').replace(",", "").replace("+", "")
    if s in ("", "--", "X"):
        return None
    try:
        return int(s)
    except ValueError:
        try:
            return float(s)
        except ValueError:
            return None


# ---------- TWSE 官方 API ----------

def twse_get(url):
    """證交所請求:每次至少間隔 TWSE_GAP 秒,失敗最多再試 TWSE_TRIES-1 次(0.4 秒、0.8 秒)。"""
    global _last_twse_at
    last_err = None
    for attempt in range(TWSE_TRIES):
        TWSE_STATS["attempts"] += 1
        wait = TWSE_GAP - (time.time() - _last_twse_at) if _last_twse_at else 0
        if wait > 0:
            time.sleep(wait)
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            _last_twse_at = time.time()
            r.raise_for_status()
            return r
        except Exception as e:  # noqa: BLE001
            _last_twse_at = time.time()
            last_err = e
            if attempt + 1 >= TWSE_TRIES:
                TWSE_STATS["failures"] += 1
                break
            TWSE_STATS["retries"] += 1
            time.sleep(TWSE_GAP * (2 ** attempt))
    raise last_err


def _attach_twse(result):
    result["twse_fetch"] = {k: TWSE_STATS[k] for k in ("attempts", "retries", "failures")}


def _emit(result):
    """印出 JSON。警告太多就讓這個 job 失敗,單一股票的失敗只計數、仍會出現在 excluded。"""
    _attach_twse(result)
    result["runtime"] = diag.snapshot()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if diag.over_threshold():
        rt = result["runtime"]
        print(f"[錯誤] 警告 {rt['warn']}、錯誤 {rt['error']} 超過門檻,掃描失敗", file=sys.stderr)
        raise SystemExit(1)


def fetch_t86(date_str):
    """三大法人買賣超日報。date_str: YYYYMMDD。回傳 (stat, rows) rows是dict list。"""
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={date_str}&selectType=ALL&response=json"
    r = twse_get(url)
    data = r.json()
    stat = data.get("stat", "")
    if stat != "OK":
        return stat, []
    fields = data.get("fields", [])
    rows = [dict(zip(fields, row)) for row in data.get("data", [])]
    return stat, rows


def fetch_stock_day(stock_no, month_first_day_str):
    """個股日成交資訊(整月)。month_first_day_str: YYYYMM01。"""
    url = (
        f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
        f"?date={month_first_day_str}&stockNo={stock_no}&response=json"
    )
    r = twse_get(url)
    data = r.json()
    if data.get("stat") != "OK":
        return []
    fields = data.get("fields", [])
    return [dict(zip(fields, row)) for row in data.get("data", [])]


def roc_to_iso(s):
    """STOCK_DAY 的日期是民國年 '115/10/22',轉成 '2026-10-22'。轉不了回傳 None。"""
    m = re.match(r"^\s*(\d{2,3})/(\d{1,2})/(\d{1,2})", str(s or ""))
    if not m:
        return None
    return f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def fetch_recent_days(stock_no, today, min_rows=6):
    """
    v11.4:取到「資料日(含)以前」的日成交資料,必要時把上個月也接進來。
    原本只抓當月,每個月前幾個交易日都會因為「本月資料只有N筆」把全部候選股排除
    (10/2~10/7 那一週就整週沒有任何訊號)。也順便過濾掉資料日之後的列,
    避免排程延遲跨日時,把「隔天」的資料誤當成當天。
    """
    iso = today.strftime("%Y-%m-%d")
    rows = [d for d in fetch_stock_day(stock_no, today.strftime("%Y%m") + "01") if (roc_to_iso(d.get("日期")) or "") <= iso]
    if len(rows) < min_rows:
        prev_month = (today.replace(day=1) - timedelta(days=1)).strftime("%Y%m") + "01"
        time.sleep(0.4)
        older = [d for d in fetch_stock_day(stock_no, prev_month) if roc_to_iso(d.get("日期"))]
        rows = older + rows
    rows.sort(key=lambda d: roc_to_iso(d.get("日期")) or "")
    return rows


def fetch_margin(date_str):
    """融資融券日報。回傳 dict: 股票代號 -> row"""
    url = f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={date_str}&selectType=ALL&response=json"
    r = twse_get(url)
    data = r.json()
    if data.get("stat") != "OK":
        return {}
    fields = data.get("fields", [])
    rows = [dict(zip(fields, row)) for row in data.get("data", [])]
    out = {}
    for row in rows:
        code = None
        for k in ("股票代號", "代號"):
            if k in row:
                code = str(row[k]).strip().strip('="')
                break
        if code:
            out[code] = row
    return out


def fetch_mi_index(date_str):
    """
    大盤加權指數當日漲跌幅(%),抓不到回傳None。
    用來判斷market_regime,個股訊號要對照大盤環境看,不是每檔都獨立判斷。

    注意:這個TWSE端點很特別,不是T86/STOCK_DAY那種單純{fields,data}格式。
    type=IND這個參數實測回傳data永遠是空的(不知道為什麼,可能是TWSE那邊本來就沒對這個
    type提供資料),必須用type=ALL,而且回傳結構是{tables:[{title,fields,data},...]},
    要自己去tables裡找title包含「價格指數」的那一個,再從它的data列裡找「指數」欄位等於
    「發行量加權股價指數」的那一列,取「漲跌百分比(%)」欄位。這是實測過的正確結構,
    不要改回type=IND或改回簡單的{fields,data}假設,之前v11.2版本就是這樣壞掉的。
    """
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={date_str}&type=ALL&response=json"
    try:
        r = twse_get(url)
        data = r.json()
        if data.get("stat") != "OK":
            return None
        for table in data.get("tables", []):
            title = table.get("title", "") or ""
            if "價格指數" not in title:
                continue
            fields = table.get("fields", [])
            try:
                idx_col = fields.index("指數")
                pct_col = fields.index("漲跌百分比(%)")
            except ValueError:
                continue
            for row in table.get("data", []):
                if len(row) > idx_col and "發行量加權股價指數" in str(row[idx_col]):
                    if len(row) > pct_col:
                        return clean_number(row[pct_col])
        return None
    except Exception as e:  # noqa: BLE001
        diag.warn(f"大盤指數抓取失敗,略過: {e}")
        return None


# ---------- 全市場排行(候選名單來源二,v11.5 取代 wantgoo)----------

def _find_col(fields, *keys):
    for i, f in enumerate(fields):
        if all(k in str(f) for k in keys):
            return i
    return None


def fetch_all_quotes(date_str):
    """
    證交所 MI_INDEX(type=ALLBUT0999)的「每日收盤行情」:全部上市股票當天的成交股數、收盤價、名稱。
    回傳 {code: {"name","vol"(股),"close"}};沒開盤或抓不到回傳 None。
    官方資料、可以查歷史日期,所以盤後回補也能用(wantgoo 只有即時排行)。
    """
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={date_str}&type=ALLBUT0999&response=json"
    r = twse_get(url)
    data = r.json()
    if data.get("stat") != "OK":
        return None
    tables = data.get("tables") or [{"fields": data.get("fields9") or data.get("fields", []),
                                     "data": data.get("data9") or data.get("data", [])}]
    for t in tables:
        fields = t.get("fields") or []
        ci, vi, pi, ni = (_find_col(fields, "證券代號"), _find_col(fields, "成交股數"),
                          _find_col(fields, "收盤價"), _find_col(fields, "證券名稱"))
        if None in (ci, vi, pi):
            continue
        out = {}
        for row in t.get("data") or []:
            code = str(row[ci]).strip().strip('="')
            if not is_plain_stock_code(code):
                continue
            vol, close = clean_number(row[vi]), clean_number(row[pi])
            if vol is None or close is None:
                continue
            out[code] = {"name": str(row[ni]).strip() if ni is not None else "", "vol": vol, "close": close}
        if out:
            return out
    return None


def market_rank(today, n_each=6, min_lots=1000, min_price=10.0, max_lookback=12):
    """
    用證交所官方全市場資料自己排「量能倍數」與「漲幅」排行:
    今天成交量 ÷ 前5個交易日平均量,以及今天收盤 ÷ 前一交易日收盤。
    只看成交量 ≥ min_lots 張、股價 ≥ min_price 的股票,避免冷門股或雞蛋水餃股量一點點就衝上榜。
    回傳 dict:volume_top / gainer_top 各 n_each 檔(code, name, value),抓不到回傳 None。
    """
    days = []
    d = today
    for _ in range(max_lookback):
        if len(days) >= 6:
            break
        try:
            q = fetch_all_quotes(d.strftime("%Y%m%d"))
        except Exception as e:  # noqa: BLE001
            diag.warn(f"全市場行情 {d:%Y-%m-%d} 抓取失敗: {e}")
            q = None
        if q:
            days.append((d.strftime("%Y-%m-%d"), q))
        elif not days:
            return None   # 資料日當天就抓不到,不硬排
        d -= timedelta(days=1)
        time.sleep(2.5)
    if len(days) < 4:
        return None
    (today_iso, cur), prevs = days[0], [q for _, q in days[1:]]
    vol_rank, gain_rank = [], []
    for code, x in cur.items():
        if x["vol"] < min_lots * 1000 or x["close"] < min_price:
            continue
        past = [p[code]["vol"] for p in prevs if code in p]
        if len(past) >= 3 and sum(past) > 0:
            vol_rank.append((x["vol"] / (sum(past) / len(past)), code))
        if code in prevs[0] and prevs[0][code]["close"] > 0:
            gain_rank.append((x["close"] / prevs[0][code]["close"] - 1, code))
    vol_rank.sort(reverse=True)
    gain_rank.sort(reverse=True)
    pick = lambda rk, k: [{"code": c, "name": cur[c]["name"], k: round(v * (100 if k == "pct" else 1), 2)} for v, c in rk[:n_each]]
    return {
        "date": today_iso,
        "days_used": [dd for dd, _ in days],
        "volume_top": pick(vol_rank, "mult"),
        "gainer_top": pick(gain_rank, "pct"),
        "filters": f"成交量≥{min_lots}張、股價≥{min_price:g}元;量能倍數=今日量÷前{len(prevs)}日均量",
        "source": "證交所 MI_INDEX 每日收盤行情(官方)",
    }


def fetch_industry_map(codes):
    """
    上市公司產業別對照(族群效應用)。抓不到某檔就跳過,不編造。
    來源:TWSE ISIN公告網頁(公開資料,含代號/名稱/產業別)。
    """
    import pandas as pd

    url = "https://isin.twse.com.tw/isin/C_public.jsp?strMode=2"
    out = {}
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        r.encoding = "big5"
        tables = pd.read_html(io.StringIO(r.text))
        if not tables:
            return out
        df = tables[0]
        for row in df.astype(str).values.tolist():
            if len(row) < 5:
                continue
            first_col = row[0].strip()
            m = re.match(r"^(\d{4})\s+(.+)$", first_col)
            if not m:
                continue
            code = m.group(1)
            if code in codes:
                industry = str(row[4]).strip()
                if industry and industry.lower() != "nan":
                    out[code] = industry
    except Exception as e:  # noqa: BLE001
        diag.warn(f"產業別對照抓取失敗,略過,族群效應標記為無法查核: {e}")
    return out


# ---------- 多空判讀技術面評分 ----------

def tech_score(net_buy_lots, is_top_buyer, volume_multiple, price_change_pct, prev_close, close, is_top_seller=False):
    """
    技術面評分,範圍 -5~+5。
    買超 +2 / 賣超 -2;全市場買超最大再 +0.5、賣超最大再 -0.5。
    量能:不是「賣超又下跌」時,爆量 +1.5、放量 +0.8(上漲那一側維持原公式)。
    賣超又下跌則對稱扣分:下跌爆量 -1.5、下跌放量 -0.8、量價同步下跌 -1、沒放量的溫和下跌 -0.5。
    買超但價跌仍是背離 -1.5,量能不加不減方向(標籤另走「中性(警示)」)。
    """
    score = 0.0
    breakdown = []
    up = price_change_pct is not None and price_change_pct > 0
    down = price_change_pct is not None and price_change_pct < 0
    volume_up = volume_multiple is not None and volume_multiple >= 1.5
    bearish_down = net_buy_lots < 0 and down

    if net_buy_lots > 0:
        score += 2
        breakdown.append("買超+2")
        if is_top_buyer:
            score += 0.5
            breakdown.append("規模最大+0.5")
    elif net_buy_lots < 0:
        score -= 2
        breakdown.append("賣超-2")
        if is_top_seller:
            score -= 0.5
            breakdown.append("規模最大賣超-0.5")

    if volume_up:
        heavy = volume_multiple >= 3.0
        if bearish_down:
            if heavy:
                score -= 1.5
                breakdown.append("下跌爆量-1.5")
            else:
                score -= 0.8
                breakdown.append("下跌放量-0.8")
        else:
            if heavy:
                score += 1.5
                breakdown.append("爆量+1.5")
            else:
                score += 0.8
                breakdown.append("放量+0.8")

    if up and volume_up:
        score += 1
        breakdown.append("量價同步上漲+1")
    elif down and volume_up and net_buy_lots > 0:
        score -= 1.5
        breakdown.append("買超但價跌背離-1.5")
    elif bearish_down and volume_up:
        score -= 1
        breakdown.append("量價同步下跌-1")
    elif up and not volume_up:
        score += 0.5
        breakdown.append("溫和上漲+0.5")
    elif bearish_down and not volume_up:
        score -= 0.5
        breakdown.append("溫和下跌-0.5")

    return round(score, 2), "、".join(breakdown)


def score_to_tag(score, diverged):
    if diverged:
        return "中性(警示)"
    if score >= 4:
        return "偏多(強)"
    if score >= 2.5:
        return "偏多"
    if score >= 1:
        return "中性偏多(力道待確認)"
    if score <= -4:
        return "偏空(強)"
    if score <= -2.5:
        return "偏空"
    if score <= -1:
        return "中性偏空(力道待確認)"
    return "中性(警示)"


def market_regime_from_pct(pct):
    if pct is None:
        return "無法確認"
    if pct >= 0.5:
        return "多頭"
    if pct <= -0.5:
        return "空頭"
    return "盤整"


# ---------- 戰績追蹤 ----------

def load_previous_flagged_stocks(today_iso):
    """
    找本地repo裡日期在今天之前、最新的一份 data/YYYY-MM-DD.json,
    取出它的focus_stocks + surge_watch(排除"候選未達標"),當作要回頭驗證的名單。
    找不到就回傳(None, [])。
    """
    # v11.4:用檔案「內容」的資料日期判斷,不用檔名。排程常延遲到隔天凌晨才跑,
    # 舊版存檔檔名是執行日,會出現 2026-10-10.json 裝的是 10/08 的資料這種錯位。
    best = None
    for f in glob.glob(os.path.join(DATA_DIR, "20*-*-*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        dd = d.get("date")
        if d.get("market_status") != "OK" or not dd or dd >= today_iso:
            continue
        if best is None or dd > best[0]:
            best = (dd, d)
    if best is None:
        return None, []
    prev_date, prev_data = best

    flagged = []
    for e in prev_data.get("focus_stocks", []) + prev_data.get("surge_watch", []):
        if e.get("signal_status") in ("訊號成立", "放量觀察", "爆量但無法人買盤,風險較高"):
            flagged.append({
                "code": e.get("code"),
                "name": e.get("name"),
                "signal_date": prev_date,
                "signal_close": e.get("close"),
                "signal_status": e.get("signal_status"),
                "tech_score": e.get("tech_score"),
            })
    return prev_date, flagged


def compute_track_record(today_iso, month_first):
    """
    回頭驗證前一個交易日標記過的股票,今天實際表現如何。
    回傳(本次新增的紀錄list, 累積統計dict)。找不到前一天資料或抓不到今天報價就盡量標記清楚,不編數字。
    """
    prev_date, flagged = load_previous_flagged_stocks(today_iso)
    new_records = []

    for item in flagged:
        code = item["code"]
        signal_close = item.get("signal_close")
        if not code or signal_close is None:
            continue
        try:
            days = fetch_stock_day(code, month_first)
        except Exception as e:  # noqa: BLE001
            diag.warn(f"戰績追蹤{code}的STOCK_DAY抓取失敗: {e}")
            continue

        if item["signal_date"][:7] != today_iso[:7]:
            try:
                days = fetch_stock_day(code, item["signal_date"][:7].replace("-", "") + "01") + days
            except Exception:  # noqa: BLE001
                pass
        # v11.4:只認日期完全相同的那一列,而且必須是訊號日的「下一個交易日」。
        # 舊版找不到就拿最後一筆頂替;中間漏跑一天時,還會把兩天的報酬當成隔日報酬記進去。
        dates = [roc_to_iso(d.get("日期")) for d in days]
        if item["signal_date"] not in dates or today_iso not in dates:
            continue
        if dates.index(today_iso) != dates.index(item["signal_date"]) + 1:
            print(f"[info] {code} 訊號日{item['signal_date']}和今天{today_iso}中間隔了交易日,不算隔日報酬", file=sys.stderr)
            continue
        today_row = days[dates.index(today_iso)]

        open_p = clean_number(today_row.get("開盤價"))
        high_p = clean_number(today_row.get("最高價"))
        low_p = clean_number(today_row.get("最低價"))
        close_p = clean_number(today_row.get("收盤價"))
        if close_p is None:
            continue

        def pct(p):
            return round((p - signal_close) / signal_close * 100, 2) if p is not None else None

        new_records.append({
            "signal_date": item["signal_date"],
            "checked_date": today_iso,
            "code": code,
            "name": item.get("name"),
            "signal_status": item.get("signal_status"),
            "tech_score": item.get("tech_score"),
            "signal_close": signal_close,
            "next_open": open_p,
            "next_high": high_p,
            "next_low": low_p,
            "next_close": close_p,
            "overnight_return_pct": pct(open_p),
            "day_high_return_pct": pct(high_p),
            "close_return_pct": pct(close_p),
        })

    # 讀取歷史累積檔,附加新紀錄
    history = []
    if os.path.exists(TRACK_RECORD_FILE):
        try:
            with open(TRACK_RECORD_FILE, encoding="utf-8") as fh:
                history = json.load(fh)
        except Exception as e:  # noqa: BLE001
            # 不能當成空歷史:接著寫回去會把累積的戰績整份洗掉
            diag.warn(f"讀取track_record.json失敗,這次不更新戰績: {e}")
            return [], track_stats([])

    # v11.4:同一個訊號只驗證一次(排程重跑、或延遲造成同一天跑兩次,都不會重複計入)
    seen = {(h.get("signal_date"), h.get("code")) for h in history}
    new_records = [r for r in new_records if (r["signal_date"], r["code"]) not in seen]
    history.extend(new_records)

    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = TRACK_RECORD_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(history, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, TRACK_RECORD_FILE)

    return new_records, track_stats(history)


def track_stats(history):
    """滾動統計(近60筆)。rebuild_track.py 也會用。"""
    recent = [h for h in history if h.get("close_return_pct") is not None][-60:]
    if recent:
        wins = [h for h in recent if h["close_return_pct"] > 0]
        stats = {
            "sample_size": len(recent),
            "win_rate_close_pct": round(len(wins) / len(recent) * 100, 1),
            "avg_close_return_pct": round(sum(h["close_return_pct"] for h in recent) / len(recent), 2),
            "avg_day_high_return_pct": round(
                sum(h["day_high_return_pct"] for h in recent if h.get("day_high_return_pct") is not None)
                / max(1, len([h for h in recent if h.get("day_high_return_pct") is not None])),
                2,
            ),
            "note": "這是根據過去實際執行結果累積算出來的統計,不是理論值;樣本數還小時(例如<20)不具統計意義,僅供參考,不構成任何保證。",
        }
    else:
        stats = {"sample_size": 0, "note": "目前還沒有足夠的歷史資料可以計算戰績統計,需要連續執行幾天後才會累積出來。"}
    return stats


def published_scan_text(iso_date):
    """這個交易日已經有一份 market_status=OK 的存檔,就回傳原始文字(不重算、不改內容)。"""
    path = os.path.join(DATA_DIR, f"{iso_date}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if data.get("market_status") == "OK" and data.get("date") == iso_date:
        return raw
    return None


# ---------- 主流程 ----------

def resolve_latest_trading_day(run_time, max_lookback_days=7):
    """
    從run_time往回找「最近一個T86有資料的交易日」,回傳(該日當作today用的datetime, 該日T86 rows, 該日T86 stat)。

    背景(v11.3修正的bug):GitHub Actions的schedule觸發,在低用量的repo上常常會延遲好幾個小時才真的執行,
    這是GitHub平台本身的已知限制,不是workflow設定錯誤,沒辦法單靠改cron時間解決。原本這支程式直接拿
    「執行當下的日曆日期」去查TWSE,一旦排程延遲到跨過午夜才真的執行,就會查到還沒開盤收盤的「明天」,
    TWSE當然回傳沒有資料,結果就被誤判成「今天沒有交易資料/還沒收盤」,但實際上前一個交易日的收盤資料
    早就好好地在TWSE那邊,只是執行時間比預期晚而已。這裡改成從執行當下的日期開始找,找不到OK就往前一天
    再試,最多往回找max_lookback_days天(留夠餘裕蓋過連假),抓到OK就用那一天當作這份報告真正代表的交易日,
    跟「程式實際是幾點被執行」脫鉤。
    """
    candidate = run_time
    last_stat = None
    for _ in range(max_lookback_days):
        date_str = candidate.strftime("%Y%m%d")
        stat, rows = fetch_t86(date_str)
        if stat == "OK":
            return candidate, rows, stat
        last_stat = stat
        candidate = candidate - timedelta(days=1)
    return run_time, [], last_stat


def main():
    diag.reset()
    TWSE_STATS["attempts"] = TWSE_STATS["retries"] = TWSE_STATS["failures"] = 0
    run_time = taipei_now()
    # 回補模式:SCAN_DATE=YYYY-MM-DD 指定要重算的交易日(backfill.yml 用)
    backfill_date = os.environ.get("SCAN_DATE", "").strip()
    if backfill_date:
        target = datetime.strptime(backfill_date, "%Y-%m-%d").replace(hour=23, tzinfo=TAIPEI)
        today, t86_rows, stat = resolve_latest_trading_day(target, max_lookback_days=1)
    else:
        today, t86_rows, stat = resolve_latest_trading_day(run_time)
    date_str = today.strftime("%Y%m%d")
    iso_date = today.strftime("%Y-%m-%d")
    month_first = today.strftime("%Y%m") + "01"

    # 非交易日或排程跨午夜重跑時,解析出來的還是上一個有資料的交易日。
    # 那天的 OK 存檔已經在,就原樣輸出,避免重算後覆蓋 data/日期.json。
    if stat == "OK" and not backfill_date and os.environ.get("SCAN_FORCE") != "1":
        raw = published_scan_text(iso_date)
        if raw is not None:
            sys.stdout.write(raw if raw.endswith("\n") else raw + "\n")
            print(f"[略過] {iso_date} 的盤後掃描已存在,不覆蓋", file=sys.stderr)
            return

    result = {
        "date": iso_date,
        "generated_at": run_time.isoformat(),
        "pipeline_version": "v11.5-realcode",
        "scope_decisions": [
            "這份JSON由GitHub Actions上的Python直接呼叫TWSE官方API算出,不經過Claude的WebFetch,"
            "所以不會有大表格漏行的問題。新聞面查核跟最終文字撰寫仍由Claude排程完成。",
            "v11.2補回族群效應/損益平衡/振幅/開盤缺口(改寫成Python時一度漏掉),"
            "新增大盤環境判斷、漲停可執行性標記、戰績追蹤(track_record),"
            "都是為了讓這套規則式評分未來有真實數據可以檢驗,不是純粹加功能。",
            "v11.3修正:改成往回找「最近一個有資料的交易日」(resolve_latest_trading_day),"
            "不再只看執行當下的日曆日期。原因是GitHub Actions排程常常延遲數小時才真的執行"
            "(GitHub平台本身的已知限制,免費方案在低用量repo上不保證準時),"
            "延遲到跨過午夜才執行時,舊邏輯會把日期算成還沒收盤的隔天,"
            "害明明已經有的收盤資料被誤判成「資料還沒準備好」。",
            "v11.4修正:月初自動接上個月日成交(原本每月前幾天全部候選股被排除);"
            "存檔改用資料日期命名、戰績追蹤改看資料日期並去重複(原本延遲跨日會錯位、同一訊號被驗證兩次);"
            "法人買超前8一定進候選名單;連續買超改看3個交易日。",
            "v11.5:候選名單來源二改用證交所官方全市場收盤行情自己排「量能倍數」與「漲幅」前6名"
            "(wantgoo 從10/12起都抓不到);官方資料可查歷史,盤後回補也適用。",
        ],
    }

    if backfill_date:
        result["backfill"] = {
            "requested_date": backfill_date,
            "note": "事後回補:法人買超前8與日成交都是官方歷史資料;wantgoo 量能/漲幅排行只有即時版,"
                    "所以候選名單改用原始存檔留下的代號(有的話),沒有原始存檔的日子只看法人買超前8。",
        }

    # T86(已經在resolve_latest_trading_day裡抓過了)
    if stat != "OK":
        result["market_status"] = "data_not_ready_or_no_trading_day"
        result["t86_stat_raw"] = stat
        _emit(result)
        return

    result["market_status"] = "OK"

    # 大盤環境
    taiex_change_pct = fetch_mi_index(date_str)
    result["market_regime"] = market_regime_from_pct(taiex_change_pct)
    result["taiex_change_pct"] = taiex_change_pct

    # 候選名單來源一(法人買超前8, 4碼純數字, 排除00開頭)
    parsed = []
    for row in t86_rows:
        code = str(row.get("證券代號", "")).strip().strip('="')
        name = str(row.get("證券名稱", "")).strip()
        net_buy_shares = clean_number(row.get("三大法人買賣超股數"))
        if not is_plain_stock_code(code) or net_buy_shares is None:
            continue
        parsed.append({"code": code, "name": name, "net_buy_lots": round(net_buy_shares / 1000)})

    parsed.sort(key=lambda x: x["net_buy_lots"], reverse=True)
    top8 = [p for p in parsed if p["net_buy_lots"] > 0][:8]
    result["institutional_buy_rank_top8"] = top8
    max_net_buy_code = top8[0]["code"] if top8 else None
    neg = [p for p in parsed if p["net_buy_lots"] < 0]
    max_net_sell_code = min(neg, key=lambda p: p["net_buy_lots"])["code"] if neg else None

    # 候選名單來源二(wantgoo 量能異常 + 漲幅排行, best-effort)
    # v11.5:wantgoo 從 10/12 起都抓不到(候選只剩法人前8),改用證交所官方全市場資料自己排行
    rank = None
    try:
        rank = market_rank(today)
    except Exception as e:  # noqa: BLE001
        diag.warn(f"全市場排行失敗,略過: {e}")
    result["market_rank"] = rank or {"note": "全市場排行這次抓不到,候選名單只有法人買超"}
    rank_codes = []
    if rank:
        for a, b in zip(rank["volume_top"], rank["gainer_top"]):
            rank_codes += [a["code"], b["code"]]
    wantgoo_codes = set(rank_codes)
    if backfill_date:
        wantgoo_codes |= {c for c in os.environ.get("SCAN_EXTRA_CODES", "").split(",") if is_plain_stock_code(c)}

    # v11.4:法人買超前8一定排前面,剩下名額才給wantgoo(原本用set再截前20,順序隨機,可能把法人買超股擠掉)
    candidate_codes = [p["code"] for p in top8]
    for c in rank_codes + sorted(wantgoo_codes - set(rank_codes)):   # 排行依名次交錯放入,不按代號排序
        if c not in candidate_codes:
            candidate_codes.append(c)
    candidate_codes = candidate_codes[:20]
    result["candidate_pool_size"] = len(candidate_codes)

    name_lookup = {p["code"]: p["name"] for p in parsed}
    for lst in ("volume_top", "gainer_top"):
        for x in (rank or {}).get(lst, []):
            name_lookup.setdefault(x["code"], x["name"])
    net_buy_lookup = {p["code"]: p["net_buy_lots"] for p in parsed}

    # 族群效應:候選名單的產業別
    industry_map = fetch_industry_map(set(candidate_codes))

    # 逐檔 STOCK_DAY,算量能倍數、當日漲跌%、技術面評分、振幅/缺口/漲停/損益平衡
    focus_stocks = []
    surge_watch = []
    excluded = []

    for code in candidate_codes:
        if backfill_date:
            time.sleep(2)   # 回補一次跑很多天,放慢一點避免被證交所暫時封鎖
        try:
            days = fetch_recent_days(code, today)
        except Exception as e:  # noqa: BLE001
            diag.warn(f"{code} STOCK_DAY抓取失敗: {e}")
            excluded.append({"code": code, "reason": f"STOCK_DAY抓取失敗: {e}"})
            continue

        if len(days) < 6:
            excluded.append({"code": code, "reason": f"近兩個月資料只有{len(days)}筆,不足以算5日均量"})
            continue
        if roc_to_iso(days[-1].get("日期")) != iso_date:
            excluded.append({"code": code, "reason": f"最新一筆日成交是{roc_to_iso(days[-1].get('日期'))},不是資料日{iso_date}(可能停牌或資料還沒更新)"})
            continue

        volumes = [clean_number(d.get("成交股數")) for d in days]
        volumes = [v for v in volumes if v is not None]
        if len(volumes) < 6:
            excluded.append({"code": code, "reason": "成交股數欄位不足"})
            continue

        today_volume = volumes[-1]
        prev5_avg = sum(volumes[-6:-1]) / 5 if len(volumes) >= 6 else None
        volume_multiple = round(today_volume / prev5_avg, 2) if prev5_avg else None

        last_row = days[-1]
        open_p = clean_number(last_row.get("開盤價"))
        high_p = clean_number(last_row.get("最高價"))
        low_p = clean_number(last_row.get("最低價"))
        close = clean_number(last_row.get("收盤價"))
        change = clean_number(last_row.get("漲跌價差"))
        prev_close = (close - change) if (close is not None and change is not None) else None
        change_pct = round(change / prev_close * 100, 2) if (change is not None and prev_close) else None

        net_buy_lots = net_buy_lookup.get(code, 0)
        is_top_buyer = code == max_net_buy_code
        is_top_seller = code == max_net_sell_code

        score, breakdown = tech_score(
            net_buy_lots, is_top_buyer, volume_multiple, change_pct, prev_close, close,
            is_top_seller=is_top_seller,
        )
        diverged = (
            change_pct is not None and change_pct < 0
            and volume_multiple is not None and volume_multiple >= 1.5
            and net_buy_lots > 0
        )
        tag = score_to_tag(score, diverged)

        # 振幅(當沖操作空間參考)
        amplitude_pct = round((high_p - low_p) / prev_close * 100, 2) if (high_p is not None and low_p is not None and prev_close) else None
        if amplitude_pct is None:
            amplitude_tag = "無法確認"
        elif amplitude_pct >= 4:
            amplitude_tag = "high_range"
        elif amplitude_pct < 1.5:
            amplitude_tag = "narrow_range"
        else:
            amplitude_tag = "normal"

        # 開盤缺口
        gap_pct = round((open_p - prev_close) / prev_close * 100, 2) if (open_p is not None and prev_close) else None
        gap_tag = "large_gap" if (gap_pct is not None and abs(gap_pct) >= 2) else "normal"

        # 漲跌幅絕對值小於 1% 標 below_cost。這是操作空間提醒,門檻維持 1%,不跟費率連動。
        # 當沖來回成本見 cost.py(約 0.23 個百分點),不是以前註解寫的 0.5% 到 0.6%。
        cost_breakeven_tag = "below_cost" if (change_pct is not None and abs(change_pct) < 1.0) else "normal"

        # 漲停可執行性(概略估算,實際跳動點位以交易所公告為準,這裡只做粗略提醒)
        limit_up_locked = False
        if prev_close:
            approx_limit = round(prev_close * 1.1, 2)
            if close is not None and close >= approx_limit * 0.998:
                limit_up_locked = True

        entry = {
            "code": code,
            "name": name_lookup.get(code, ""),
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close,
            "change": change,
            "net_buy_lots": net_buy_lots,
            "volume_multiple": volume_multiple,
            "tech_score": score,
            "tech_breakdown": breakdown,
            "tag": tag,
            "price_volume_diverged": diverged,
            "amplitude_pct": amplitude_pct,
            "amplitude_tag": amplitude_tag,
            "gap_pct": gap_pct,
            "gap_tag": gap_tag,
            "cost_breakeven_tag": cost_breakeven_tag,
            "limit_up_locked": limit_up_locked,
            "sector": industry_map.get(code, "無法查核"),
        }

        if volume_multiple is not None and volume_multiple >= 3.0 and net_buy_lots > 0:
            entry["signal_status"] = "訊號成立"
            focus_stocks.append(entry)
        elif volume_multiple is not None and volume_multiple >= 3.0 and net_buy_lots <= 0:
            entry["signal_status"] = "爆量但無法人買盤,風險較高"
            focus_stocks.append(entry)
        elif volume_multiple is not None and 1.5 <= volume_multiple < 3.0 and net_buy_lots > 0:
            entry["signal_status"] = "放量觀察"
            surge_watch.append(entry)
        else:
            entry["signal_status"] = "候選未達標"
            surge_watch.append(entry)

    # 族群效應:候選名單裡≥2檔同產業才算成立
    sector_counts = {}
    for e in focus_stocks + surge_watch:
        sec = e.get("sector")
        if sec and sec != "無法查核":
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
    for e in focus_stocks + surge_watch:
        sec = e.get("sector")
        if sec in sector_counts and sector_counts[sec] >= 2:
            e["sector_cluster"] = f"族群效應成立({sec},同族群{sector_counts[sec]}檔上榜)"
        elif sec == "無法查核":
            e["sector_cluster"] = "無法查核"
        else:
            e["sector_cluster"] = "無族群效應"

    result["focus_stocks"] = focus_stocks
    result["surge_watch"] = sorted(surge_watch, key=lambda e: e.get("volume_multiple") or 0, reverse=True)[:5]
    result["excluded_incomplete_volume_data"] = excluded

    # 融資融券增減(只對爆量/放量的股票查)
    interesting_codes = {e["code"] for e in focus_stocks} | {e["code"] for e in result["surge_watch"]}
    if interesting_codes:
        try:
            margin_today = fetch_margin(date_str)
            margin_prev = {}
            for i in range(1, 6):
                prev_date = (today - timedelta(days=i)).strftime("%Y%m%d")
                margin_prev = fetch_margin(prev_date)
                if margin_prev:
                    break
            for e in focus_stocks + result["surge_watch"]:
                code = e["code"]
                today_row = margin_today.get(code)
                prev_row = margin_prev.get(code)
                if today_row and prev_row:
                    today_bal = clean_number(today_row.get("融資今日餘額") or today_row.get("今日餘額"))
                    prev_bal = clean_number(prev_row.get("融資今日餘額") or prev_row.get("今日餘額"))
                    if today_bal is not None and prev_bal is not None:
                        e["margin_change"] = today_bal - prev_bal
        except Exception as e:  # noqa: BLE001
            diag.warn(f"融資融券抓取失敗,略過: {e}")

    # 連續買超天數(查最近3天T86,比對同一批候選股)
    try:
        buy_history = {code: [] for code in interesting_codes}
        ok_days = 0
        for i in range(0, 8):   # v11.4:往回找3個「交易日」(原本只看3個日曆天,週一只會看到1天)
            if ok_days >= 3:
                break
            d = (today - timedelta(days=i)).strftime("%Y%m%d")
            s, rows = fetch_t86(d)
            if s != "OK":
                continue
            ok_days += 1
            day_net = {}
            for row in rows:
                code = str(row.get("證券代號", "")).strip().strip('="')
                nb = clean_number(row.get("三大法人買賣超股數"))
                if code in interesting_codes and nb is not None:
                    day_net[code] = nb
            for code in interesting_codes:
                if code in day_net:
                    buy_history[code].append(day_net[code] > 0)

        for e in focus_stocks + result["surge_watch"]:
            hist = buy_history.get(e["code"], [])
            if not hist:
                e["consecutive_buy_days"] = "無法確認"
                continue
            streak = 0
            for is_buy in hist:  # hist[0]是今天
                if is_buy:
                    streak += 1
                else:
                    break
            e["consecutive_buy_days"] = streak if streak > 0 else "無法確認"
    except Exception as e:  # noqa: BLE001
        diag.warn(f"連續買超天數計算失敗,略過: {e}")

    # 戰績追蹤:回頭驗證前一個交易日標記過的股票,今天實際表現如何
    # (回補模式不在這裡算,補完後由 rebuild_track.py 依相鄰交易日整份重建)
    if backfill_date:
        _emit(result)
        return
    try:
        track_new, track_stats = compute_track_record(iso_date, month_first)
        result["track_record_new_entries"] = track_new
        result["track_record_stats"] = track_stats
    except Exception as e:  # noqa: BLE001
        diag.warn(f"戰績追蹤計算失敗,略過: {e}")
        result["track_record_stats"] = {"sample_size": 0, "note": "本次執行時戰績追蹤計算失敗,不影響其他資料"}

    _emit(result)


if __name__ == "__main__":
    main()
