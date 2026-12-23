#!/usr/bin/env python3
"""
爆量雷達 - 盤中資料擷取(GitHub Actions 開盤期間每 3~5 分鐘跑一次)

資料來源:鉅亨網(cnyes)公開 JSON API。直接用 Python 打 API,不透過會讀網頁摘要的工具。
產出(都放在 data/,由首頁 index.html(AI 版)與 classic.html(經典版)在 GitHub Pages 顯示):
- intraday_latest.json   最新報價、CDP/波段高低、觸及回測、量能倍數、開盤爆量、焦點成績單
- intraday_history.json  今天每個時間點的價格與累積成交量(畫走勢小圖、算量能曲線用,隔天重置)
- daily_official.json    每檔近 260 根正式日K(逐檔追蹤,收盤後 13:32 起再整批重抓一次)
- daily_bars.json        用報價滾動累積的近似日K(正式日K抓不到時的備援)
- volume_curve.json      每檔每天「累積量占全天量」曲線,累積 5 天後取代內建估計曲線
- focus_log.json         焦點成績單:量能達標的標的與收盤時的表現

主要計算:
- CDP 壓力/支撐:CDP=(高+低+2*收)/4,近高 NH=2*CDP-低,近低 NL=2*CDP-高,用前一個交易日
  的正式日K。前一日振幅太小(漲跌停鎖死;ETF 另訂較低門檻)視為不可靠,改用 5 日高低。
- 波段高低(5/10/20日)、均線、量能密集區、疊加區(不同類的線落在同一區)。
- 觸及回測:逐日只用當時看得到的資料,統計碰到線後收盤明確離開的比例;
  另外算「隨機價位」對照組、碰線後隔天與第3天、放量與大盤強弱的分組。
- 量能倍數 = 累積量 / (近20日日成交量中位數 x 此時間點一般已成交比例)。
- 非交易日判斷:報價自己的最新成交時間不是今天,整輪略過、不覆蓋上一個交易日的資料。

用法:python intraday.py
"""

import json
import math
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

import diag

# 收盤復盤、盤中走勢存檔、策略驗證放在另外兩個檔案;萬一 repo 裡還沒有這兩個檔,
# 這裡只會跳過那些功能,即時報價照常更新,不會整支程式掛掉。
try:
    import review
except ImportError:
    review = None
try:
    import lab
except ImportError:
    lab = None
try:
    import health
except ImportError:
    health = None
try:
    import bias
except ImportError:
    bias = None
try:
    import sjquote          # 永豐即時報價(主來源);沒有金鑰或失敗時自動退回鉅亨
except ImportError:
    sjquote = None
import corp

TAIPEI = ZoneInfo("Asia/Taipei")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; personal-trading-dashboard/1.0)"}
TIMEOUT = 20
DATA_DIR = "data"
OUT_FILE = os.path.join(DATA_DIR, "intraday_latest.json")
HISTORY_FILE = os.path.join(DATA_DIR, "intraday_history.json")
CURVE_FILE = os.path.join(DATA_DIR, "volume_curve.json")     # 每檔每天的「累積量占全天量比例」曲線(越累積越準)
UNIVERSE_FILE = os.path.join(DATA_DIR, "universe.json")       # 全市場代號與前一交易日成交量(每天更新一次)
MARKET_FILE = os.path.join(DATA_DIR, "market_scan.json")      # 全市場爆量榜(試跑)
MARKET_DIR = os.path.join(DATA_DIR, "mkt")                    # 全市場每日快照(一天一檔,舊的不會被改寫)
UVOL_FILE = os.path.join(DATA_DIR, "universe_vol.json")       # 每檔最近20個交易日成交量(自己累積,當作量能基準)
FIELDS_FILE = os.path.join(DATA_DIR, "debug_fields.json")     # 報價原始欄位樣本(查有沒有內外盤)
SIGNAL_FILE = os.path.join(DATA_DIR, "signal_log.json")     # 訊號實驗室:各策略在固定時間點的候選名單與收盤結果
FOCUS_FILE = os.path.join(DATA_DIR, "focus_log.json")       # 焦點成績單:每天哪些標的達標、之後表現如何
DAILY_BARS_FILE = os.path.join(DATA_DIR, "daily_bars.json")
DAILY_OFFICIAL_FILE = os.path.join(DATA_DIR, "daily_official.json")
CNYES_HISTORY_URL = "https://ws.api.cnyes.com/ws/api/v1/charting/history"
OFFICIAL_KEEP_DAYS = 260              # 每檔最多留幾根日K(約一年),回測樣本才夠多
ETF_LOW_RELIABILITY_RANGE_PCT = 0.5   # ETF 單日振幅本來就小,CDP 可靠度門檻另外放寬
LOW_RELIABILITY_RANGE_PCT = 1.5   # 前一日(高-低)/收 小於這個百分比,視為CDP參考性低
OFFICIAL_MISMATCH_PCT = 0.3       # 正式日K收盤和今天報價的昨收差超過這個百分比(且超過0.05元),視為對不上,不採用
OFFICIAL_MAX_AGE_DAYS = 7          # 正式日K最後一根距今超過幾天,視為過期
HISTORY_FETCH_DAYS = 100           # 備用:長區間抓不到時退回的日曆天數(約65個交易日)
HISTORY_FETCH_DAYS_LONG = 400      # 優先向日K API要的日曆天數(約260個交易日)
REFRESH_BUDGET_SECONDS = 90        # 每一輪抓日K最多花幾秒,超過就留給下一輪繼續
HISTORY_TIMEOUT = 8
HISTORY_RETRY_GAP_FAIL = 600       # 今天還有沒抓到的股票時,隔幾秒再重試
LIMIT_MOVE_PCT = 9.3               # 前一日漲跌幅超過這個百分比,視為漲停/跌停
MAX_POINTS_PER_DAY = 240          # 09:15 前每分鐘、之後約 2~3 分鐘一輪,一天約 130 筆;太少會把早盤切掉(10/29 只剩 10:53 以後)
MAX_HISTORY_DAYS = 10
VOLUME_LOOKBACK_DAYS = 5
CDP_TREND_POINTS = 6  # 趨勢最多顯示幾個點(含今天)


CNYES_QUOTE_URL = "https://ws.api.cnyes.com/ws/api/v1/quote/quotes/{codes}"

# 6大盤指數(cnyes代碼, 顯示名稱)
INDICES = [
    ("TWS:TSE01:INDEX", "加權指數"),
    ("TWS:OTC01:INDEX", "櫃買指數"),
    ("GI:DJI:INDEX", "道瓊"),
    ("GI:IXIC:INDEX", "NASDAQ"),
    ("GI:INX:INDEX", "S&P500"),
    ("GI:SOX:INDEX", "費城半導體"),
    ("TWF:TXF:FUTURES", "台指期"),   # 近月台指期(含夜盤),看開盤方向;網頁另外算期現價差
]
TW_TIME_CODES = ("TWS:TSE01:INDEX", "TWS:OTC01:INDEX")   # 「報價時間」只看台股(美股、夜盤時間會比台股收盤晚)
TRADE_FLAGS_FILE = os.path.join(DATA_DIR, "trade_flags.json")

# 自選股(代碼: 名稱)—— 來源:阿文國泰證券App自選股6個分頁彙整(皇太后、行動自選1~5),2026-10-15
WATCHLIST_NAMES = {
    "2455": "全新", "3374": "精材", "2408": "南亞科", "2344": "華邦電",
    "6147": "頎邦", "8021": "尖點", "8039": "台虹", "8358": "金居",
    "3264": "欣銓", "4979": "華星光", "3105": "穩懋", "6173": "信昌電",
    "3016": "嘉晶", "1727": "中華化", "8042": "金山電", "3027": "盛達",
    "4303": "信立", "8111": "立碁", "1815": "富喬", "2630": "亞航",
    "2883": "凱基金", "2881": "富邦金", "2313": "華通", "4919": "新唐",
    "6217": "中探針", "1303": "南亞", "3051": "力特", "6937": "天虹",
    "2337": "旺宏", "6257": "矽格", "3090": "日電貿", "2303": "聯電",
    "2379": "瑞昱", "2609": "陽明", "3231": "緯創", "3707": "漢磊",
    "5425": "台半", "2481": "強茂", "3588": "通嘉", "5347": "世界",
    "6182": "合晶", "2351": "順德", "2449": "京元電子", "6239": "力成",
    "8150": "南茂", "4958": "臻鼎-KY", "3037": "欣興", "6488": "環球晶",
    "3490": "單井", "2409": "友達", "2882": "國泰金", "2327": "國巨",
    "3624": "光頡", "3605": "宏致", "6456": "GIS-KY", "2492": "華新科",
    "4991": "環宇-KY", "6278": "台表科", "3042": "晶技", "2606": "裕民",
    "6140": "訊達", "1316": "上曜", "1802": "台玻", "3706": "神達",
    "2365": "昆盈", "7781": "昕力資*", "2887": "台新新光金", "2049": "上銀",
    "4576": "大銀微系統", "2359": "所羅門", "0050": "元大台灣50", "009816": "凱基台灣TOP50",
    "00981A": "主動統一台股增長", "00685L": "群益臺灣加權正2", "00631L": "元大台灣50正2",
    "8033": "雷虎", "6505": "台塑化", "2368": "金像電", "6209": "今國光",
}

# 資金流向用的族群分類(只影響「資金流向」區塊的分組,不影響其他功能;ETF不計入,避免槓桿ETF的大量成交蓋過個股)
WATCH_GROUPS = {
    "記憶體": ["2408", "2344", "2337"],
    "晶圓與材料": ["2303", "5347", "6488", "6182", "3016", "3707", "3105"],
    "IC設計": ["2379", "4919", "3588"],
    "封測": ["3264", "6257", "2449", "6239", "8150", "6147", "3374", "2351"],
    "設備探針": ["6217", "8021", "6937", "3490"],
    "PCB載板": ["3037", "4958", "2313", "8039", "8358", "1815", "2368", "1802"],
    "被動元件": ["2327", "3624", "2492", "6173", "3042", "5425", "2481", "3090", "8042"],
    "光通訊": ["4979", "4991", "8111"],
    "AI伺服器": ["3231", "3706", "2365", "3605", "6278"],
    "機器人": ["2049", "4576", "2359"],
    "面板光電": ["2409", "6456", "3051"],
    "金融": ["2883", "2881", "2882", "2887"],
    "航運航空": ["2609", "2606", "2630"],
    "塑化傳產": ["1303", "6505", "1727", "4303", "1316"],
    "國防無人機": ["8033", "6209"],
    "其他": ["3027", "6140", "2455", "7781"],
}
GROUP_OF = {c: g for g, cs in WATCH_GROUPS.items() for c in cs}


def _clean(obj):
    """NaN/Infinity不是合法JSON,網頁JSON.parse會直接失敗,全部轉成null。"""
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return obj


def write_json_atomic(path, obj, **kw):
    """先寫到暫存檔再用 os.replace 覆蓋,中途中斷/磁碟錯誤時原檔案不會被寫壞。"""
    text = json.dumps(_clean(obj), ensure_ascii=False, allow_nan=False, **kw)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def taipei_now():
    return datetime.now(TAIPEI)


def _sj_rows(stock_codes):
    """用永豐快照抓股票;任何錯誤都回傳空 dict,交給鉅亨。"""
    if sjquote is None or not stock_codes:
        return {}
    try:
        return sjquote.stock_rows(stock_codes)
    except Exception as e:  # noqa: BLE001
        print(f"[警告] 永豐報價失敗,改用鉅亨: {type(e).__name__}: {str(e)[:120]}")
        return {}


QUOTE_LAG_MAX = 120        # 盤中所有報價都落後超過幾秒,就當成來源停住


def is_stale_day(row, today):
    """報價時間不是今天:開盤頭一兩輪,還沒成交的股票會帶昨天的價量。沒有時間戳就照用。"""
    ts = (row or {}).get("200007")
    return bool(ts) and datetime.fromtimestamp(ts, TAIPEI).strftime("%Y-%m-%d") != today


def quote_lag(run_time, newest_ts):
    """盤中(09:00~13:25)最新一筆報價落後幾秒;其他時間沒有連續成交,回 0。"""
    if not 540 <= run_time.hour * 60 + run_time.minute < 805:
        return 0
    return run_time.timestamp() - newest_ts


def fetch_quotes(codes):
    """先用永豐抓股票(TWS:xxxx:STOCK),抓不到的股票和指數/美股/台指期再用鉅亨補。
    回傳格式不變:{cnyes代碼: 報價列}。"""
    stock = [c.split(":")[1] for c in codes if c.startswith("TWS:") and c.endswith(":STOCK")]
    sj = _sj_rows(stock)
    out = {f"TWS:{c}:STOCK": row for c, row in sj.items()}
    if sjquote is not None and any(c in sjquote.INDEX_CODES.values() for c in codes):
        try:
            out.update({c: r for c, r in sjquote.index_rows().items() if c in codes})   # 加權、櫃買也用永豐(10/29 鉅亨指數曾整批抓不到)
        except Exception as e:  # noqa: BLE001
            print(f"[警告] 永豐指數失敗,改用鉅亨: {e}")
    rest = [c for c in codes if c not in out]
    if sj:
        print(f"[報價來源] 永豐 {len(sj)} 檔,鉅亨補 {len(rest)} 筆(含指數)")
    try:
        out.update(fetch_quotes_cnyes(rest))
    except Exception as e:  # noqa: BLE001
        if not sj:
            raise           # 兩邊都失敗:跟以前一樣讓這一輪明顯失敗
        print(f"[警告] 鉅亨補抓失敗(指數等這一輪空白,股票照常用永豐): {e}")
    return out


def fetch_quotes_cnyes(codes):
    """codes: list of cnyes代碼字串。不帶 column 參數——帶了反而只會拿到精簡欄位,
    不帶才會拿到完整欄位(含高低開收、漲跌停價)。一次最多抓50筆,分批呼叫。
    單一批次失敗時重試最多3次(間隔遞增1秒/2秒),應付網路瞬斷;連續3次都失敗才真的
    往外拋例外,讓main()中止、這次排程失敗(寧可明顯失敗,也不要默默寫出半套資料)。"""
    out = {}
    batch_size = 50
    for i in range(0, len(codes), batch_size):
        batch = codes[i:i + batch_size]
        url = CNYES_QUOTE_URL.format(codes=",".join(batch))
        last_err = None
        body = None
        for attempt in range(3):
            try:
                resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
                resp.raise_for_status()
                body = resp.json()
                break
            except (requests.RequestException, ValueError) as e:
                last_err = e
                if attempt < 2:
                    time.sleep(attempt + 1)
        if body is None:
            raise last_err
        for row in body.get("data", []):
            out[row.get("0")] = row
    return out


def row_to_quote(row, fallback_code, fallback_name):
    if row is None:
        return {
            "code": fallback_code, "name": fallback_name,
            "last": None, "change": None, "pct": None,
            "open": None, "high": None, "low": None, "prev_close": None,
            "volume": None, "ts": None,
        }
    last = row.get("6")
    change = row.get("11")
    prev_close = row.get("21")
    if prev_close is None and last is not None and change is not None:
        prev_close = round(last - change, 4)
    return {
        "code": fallback_code,
        "name": row.get("200009") or fallback_name,
        "last": last,
        "change": change,
        "pct": row.get("56"),
        "open": row.get("19"),
        "high": row.get("12"),
        "low": row.get("13"),
        "prev_close": prev_close,
        "volume": row.get("200013"),
        "upper_limit": row.get("75"),
        "lower_limit": row.get("76"),
        "limit_flag": row.get("200025"),
        "ts": row.get("200007"),
        "amount_raw": row.get("200067"),   # 累積成交金額(單位由 normalize_amounts 自動判斷)
    }


AMOUNT_UNITS = (1, 1e3, 1e4, 1e6, 1e8)   # 報價API的成交金額可能是元、千元、萬元、百萬、億,先試出是哪一種


def normalize_amounts(quotes):
    """把報價API的成交金額欄位(200067)換成「億元」存進 q["amt"]。
    單位不寫死:用全部股票「金額 ÷ (張數×1000×現價)」的中位數,挑最接近1的單位;
    單檔換算後跟「量×價」差太多(低於0.6倍或超過1.6倍)就不採用,改回 None,
    資金流向會自動退回原本的「量×價」估算。回傳採用的單位(找不到合理單位回傳 None)。"""
    ratios = []
    for q in quotes:
        raw, vol, last = q.get("amount_raw"), q.get("volume"), q.get("last")
        if _num_ok(raw, vol, last) and raw > 0 and vol > 0 and last > 0:
            ratios.append(raw / (vol * 1000 * last))
    unit = None
    if len(ratios) >= 5:
        med = _median(ratios)
        best = min(AMOUNT_UNITS, key=lambda u: abs(math.log(med * u)))
        if 0.6 <= med * best <= 1.6:
            unit = best
    for q in quotes:
        raw, vol, last = q.get("amount_raw"), q.get("volume"), q.get("last")
        q["amt"] = None
        if unit and _num_ok(raw, vol, last) and raw > 0 and vol > 0 and last > 0:
            r = raw * unit / (vol * 1000 * last)
            if 0.6 <= r <= 1.6:
                q["amt"] = round(raw * unit / 1e8, 4)
        q.pop("amount_raw", None)
    return unit


# ---- 開盤爆量偵測(09:00~09:30)----
# 作法:今天累積成交量 / (近20日日成交量中位數 × 此刻「正常情況下已經成交的比例」)。
# 「正常已成交比例」是台股常見的U型量能估計曲線(開盤集中、尾盤再放大),不是每檔實測值,
# 所以倍數當「相對強弱」看,不是精確數字。方向只看漲跌幅:量大+上漲=疑似進場,量大+下跌=疑似出場
# (成交量本身分不出買方賣方,這是推測)。
OPENING_START_MIN = 0       # 09:00
OPENING_END_MIN = 31        # 09:31 之前的那一輪還算
OPENING_CURVE = [(0, 0.012), (1, 0.03), (5, 0.06), (10, 0.09), (15, 0.115), (20, 0.135), (30, 0.165), (60, 0.30), (120, 0.52), (270, 1.0)]
OPEN_MIN_VOL = 200          # 累積量低於200張不判斷(太容易被單筆撐起來)
OPEN_PACE_ALERT = 3.0       # 倍數>=3 列入(實測自選股約前10%)
OPEN_PACE_STRONG = 6.0      # 倍數>=6 標強烈
OPEN_FLAT_PCT = 0.5         # 漲跌幅絕對值<0.5%算「方向不明」
OPEN_AVG_DAYS = 20


def curve_frac(m):
    if m <= OPENING_CURVE[0][0]:
        return OPENING_CURVE[0][1]
    for (m0, f0), (m1, f1) in zip(OPENING_CURVE, OPENING_CURVE[1:]):
        if m <= m1:
            return f0 + (f1 - f0) * (m - m0) / (m1 - m0)
    return 1.0


CURVE_GRID = [1, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 270]   # 開盤後第幾分鐘
CURVE_KEEP_DAYS = 20        # 和 daytrade_lab.PACE_DAYS 一致:多空分數的量能要用前 20 天同一時間的累積量
CURVE_MIN_DAYS = 5          # 單檔至少累積幾天才開始採用自己的曲線
CURVE_SHRINK_N = 5          # 採用比例 = n/(n+5);天數越多越信自己的曲線
FOCUS_LOG_PACE = 2.5        # 量能倍數>=2.5 才記進成績單
FOCUS_KEEP_DAYS = 60


def _interp(points, m):
    """points=[(minute, value)] 由小到大;線性內插,超出範圍取端點。"""
    if m <= points[0][0]:
        return points[0][1]
    for (m0, v0), (m1, v1) in zip(points, points[1:]):
        if m <= m1:
            return v0 + (v1 - v0) * (m - m0) / (m1 - m0) if m1 > m0 else v1
    return points[-1][1]


def _median(vals):
    vs = sorted(vals)
    n = len(vs)
    return vs[n // 2] if n % 2 else (vs[n // 2 - 1] + vs[n // 2]) / 2


def load_curves():
    """回傳 (每檔曲線字典, 全體合併曲線)。合併曲線用所有股票所有天的中位數,資料不夠(<100筆)就是 None,改用內建估計曲線。"""
    data = load_json_safe(CURVE_FILE, {}) or {}
    per = {}
    for _d, day in (data.get("days") or {}).items():
        for code, fr in day.items():
            if isinstance(fr, list) and len(fr) == len(CURVE_GRID):
                per.setdefault(code, []).append(fr)
    pooled = None
    allv = [fr for lst in per.values() for fr in lst]
    if len(allv) >= 100:
        pooled = [_median([fr[i] for fr in allv]) for i in range(len(CURVE_GRID))]
        for i in range(1, len(pooled)):
            pooled[i] = max(pooled[i], pooled[i - 1])
    return per, pooled


def frac_for(code, m, per, pooled):
    m = min(m, 270)
    if pooled:
        gen = _interp([(0, 0.0)] + list(zip(CURVE_GRID, pooled)), m)
    else:
        gen = curve_frac(m)
    lst = (per or {}).get(code) or []
    if len(lst) >= CURVE_MIN_DAYS:
        med = [_median([fr[i] for fr in lst]) for i in range(len(CURVE_GRID))]
        for i in range(1, len(med)):
            med[i] = max(med[i], med[i - 1])
        mine = _interp([(0, 0.0)] + list(zip(CURVE_GRID, med)), m)
        n = len(lst)
        return max(0.003, (n * mine + CURVE_SHRINK_N * gen) / (n + CURVE_SHRINK_N))
    return max(0.003, gen)


def _minute_of(iso, day_start):
    try:
        return (datetime.fromisoformat(iso) - day_start).total_seconds() / 60
    except (ValueError, TypeError):
        return None


def _day_start(run_time):
    return run_time.replace(hour=9, minute=0, second=0, microsecond=0)


def record_focus(run_time, watchlist_out, regime=None):
    """盤中每一輪:量能倍數>=FOCUS_LOG_PACE 的標的,當天第一次出現就記下時間、價格、方向。
    regime=當下大盤判定(weak/normal/strong),每輪覆蓋,收盤那輪的值就是當天的最終判定,成績單依此分組。"""
    today = run_time.strftime("%Y-%m-%d")
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    if not (2 < m <= 271):
        return
    log = load_json_safe(FOCUS_FILE, {}) or {}
    days = log.setdefault("days", {})
    day = days.setdefault(today, {"picks": {}, "evaluated": False})
    if day.get("evaluated"):
        return
    changed = False
    if regime and day.get("regime") != regime:
        day["regime"] = regime
        changed = True
    for q in watchlist_out:
        pace, last = q.get("pace"), q.get("last")
        if not (_num_ok(pace) and _num_ok(last)) or pace < FOCUS_LOG_PACE or q["code"] in day["picks"]:
            continue
        pct = q.get("pct")
        side = "flat" if (not _num_ok(pct) or abs(pct) < 0.5) else ("in" if pct > 0 else "out")
        day["picks"][q["code"]] = {"name": q.get("name"), "t": run_time.isoformat(), "price": last, "pct": pct,
                                   "pace": pace, "side": side}
        changed = True
    if changed:
        for d in sorted(days)[:-FOCUS_KEEP_DAYS]:
            days.pop(d, None)
        write_json_atomic(FOCUS_FILE, log, separators=(",", ":"))


def curve_from_cum(cum_pts):
    """[(開盤後第幾分鐘, 累積量), ...](按時間排好)→ 每個 CURVE_GRID 時點的「累積量 / 全天量」。全天量太少回傳 None。"""
    if not cum_pts or cum_pts[-1][1] < OPEN_MIN_VOL:
        return None
    final = cum_pts[-1][1]
    xs = [(0.0, 0.0)] + list(cum_pts)
    return [round(min(1.0, _interp(xs, g) / final), 4) for g in CURVE_GRID]


def curves_from_k1m(today):
    """永豐今天的 1 分K 暫存(load_k5 寫的 k1m_today.json)→ {代號: 量能曲線}。1 分K 的時間是「這一分鐘結束」。"""
    cache = load_json_safe(K1M_CACHE_FILE, {}) or {}
    if cache.get("date") != today or sjquote is None:
        return {}
    end_label = sjquote.guess_end_label(cache.get("rows") or {})
    out = {}
    for code, rows in (cache.get("rows") or {}).items():
        cum, pts = 0.0, []
        for m, _o, _h, _l, _c, v in rows:
            cum += v
            pts.append((m - 9 * 60 + (0 if end_label else 1), cum))
        if pts and pts[-1][0] >= 265:                 # 要有收盤前的資料才算完整的一天
            c = curve_from_cum(pts)
            if c:
                out[code] = c
    return out


def process_end_of_day(run_time):
    """13:31 之後第一輪(歷史檔已含收盤前最後一筆):
    1) 把今天每檔的累積量曲線存進 volume_curve.json;2) 評估今天焦點名單收盤時的結果。"""
    today = run_time.strftime("%Y-%m-%d")
    ds = _day_start(run_time)
    m_now = (run_time - ds).total_seconds() / 60
    if m_now < 271:
        return
    hist = load_json_safe(HISTORY_FILE, {}) or {}
    if hist.get("date") != today:
        return
    pts = []
    for p in hist.get("points") or []:
        mm = _minute_of(p.get("t"), ds)
        if mm is not None and p.get("wlv"):
            pts.append((mm, p))
    if len(pts) < 20 or pts[-1][0] < 268:
        return
    # 1) 量能曲線:優先用永豐 1 分K(整天每分鐘都有,最準);沒有的(ETF、沒抓到的)才用每輪快照的累積量
    cur = load_json_safe(CURVE_FILE, {}) or {}
    days = cur.setdefault("days", {})
    if today not in days:
        day = curves_from_k1m(today)
        codes = set()
        for _m, p in pts:
            codes.update(p["wlv"].keys())
        for code in codes - set(day):
            series = [(mm, p["wlv"][code]) for mm, p in pts if _num_ok(p["wlv"].get(code))]
            if len(series) < 20:
                continue
            final = series[-1][1]
            if final < OPEN_MIN_VOL:
                continue
            xs = [(0.0, 0.0)] + [(mm, v) for mm, v in series]
            day[code] = [round(min(1.0, _interp(xs, g) / final), 4) for g in CURVE_GRID]
        days[today] = day
        for d in sorted(days)[:-CURVE_KEEP_DAYS]:
            days.pop(d, None)
        write_json_atomic(CURVE_FILE, cur, separators=(",", ":"))
    # 2) 焦點成績單
    log = load_json_safe(FOCUS_FILE, {}) or {}
    d = (log.get("days") or {}).get(today)
    if d and not d.get("evaluated"):
        for code, pk in d["picks"].items():
            t0 = _minute_of(pk["t"], ds)
            prices = [(mm, p["wl"][code]) for mm, p in pts if t0 is not None and mm >= t0 and _num_ok((p.get("wl") or {}).get(code))]
            if len(prices) < 2:
                continue
            first = pk["price"]
            close = prices[-1][1]
            # 對照組:同一段時間(被標記到收盤)全部自選股的平均漲跌,用來看這檔有沒有比大盤平均強
            rs = []
            for c2, p1 in (pts[-1][1].get("wl") or {}).items():
                if c2 not in GROUP_OF:      # ETF不計入
                    continue
                p0 = next((p["wl"][c2] for mm, p in pts if mm >= t0 and _num_ok((p.get("wl") or {}).get(c2))), None)
                if _num_ok(p0, p1) and p0 > 0:
                    rs.append((p1 / p0 - 1) * 100)
            if len(rs) >= 20:
                pk["mkt"] = round(sum(rs) / len(rs), 2)
            up = max((v - first) / first * 100 for _m, v in prices)
            dn = min((v - first) / first * 100 for _m, v in prices)
            pk["ret"] = round((close - first) / first * 100, 2)
            pk["up"] = round(up, 2)
            pk["dn"] = round(dn, 2)
        d["evaluated"] = True
        write_json_atomic(FOCUS_FILE, log, separators=(",", ":"))


def focus_stats():
    """彙總焦點成績單:依方向、依量能倍數分組。進場=收盤高於記錄價算對,出場=收盤低於記錄價算對。"""
    log = load_json_safe(FOCUS_FILE, {}) or {}
    ev_days = [d for d, v in (log.get("days") or {}).items() if v.get("evaluated")]
    rows = []
    for d in ev_days:
        rg = log["days"][d].get("regime")
        for code, pk in log["days"][d]["picks"].items():
            if "ret" in pk:
                rows.append(dict(pk, regime=rg))

    def agg(rs, side):
        if not rs:
            return {"n": 0}
        n = len(rs)
        if side == "in":
            win = sum(1 for r in rs if r["ret"] > 0)
            fav = [r["up"] for r in rs]
            adv = [r["dn"] for r in rs]
            rets = [r["ret"] for r in rs]
        else:
            win = sum(1 for r in rs if r["ret"] < 0)
            fav = [-r["dn"] for r in rs]
            adv = [-r["up"] for r in rs]
            rets = [-r["ret"] for r in rs]
        sg = 1 if side == "in" else -1
        ex = [sg * (r["ret"] - r["mkt"]) for r in rs if "mkt" in r]
        return {"n": n, "win": win, "avg_ret": round(sum(rets) / n, 2), "avg_fav": round(sum(fav) / n, 2),
                "avg_adv": round(sum(adv) / n, 2),
                "avg_excess": round(sum(ex) / len(ex), 2) if ex else None, "n_ex": len(ex)}

    out = {"days": len(ev_days), "n": len(rows)}
    for side in ("in", "out"):
        out[side] = agg([r for r in rows if r["side"] == side], side)
    out["flat"] = {"n": sum(1 for r in rows if r["side"] == "flat")}
    buckets = {}
    for nm, lo, hi in (("2.5-4", 2.5, 4), ("4-6", 4, 6), ("6+", 6, 1e9)):
        sub = [r for r in rows if r["side"] in ("in", "out") and lo <= r["pace"] < hi]
        win = sum(1 for r in sub if (r["ret"] > 0 if r["side"] == "in" else r["ret"] < 0))
        buckets[nm] = {"n": len(sub), "win": win}
    out["buckets"] = buckets
    # 依當天大盤強弱分組(弱勢日追高容易被拉回,混在一起平均會失真)
    by = {}
    for rg in ("strong", "normal", "weak"):
        sub = [r for r in rows if r.get("regime") == rg]
        if sub:
            by[rg] = {"days": len({r["t"][:10] for r in sub}), "in": agg([r for r in sub if r["side"] == "in"], "in"),
                      "out": agg([r for r in sub if r["side"] == "out"], "out")}
    out["by_regime"] = by
    return out


# ---- 訊號實驗室 ----
# 每天在 09:30/10:30/12:00/13:00 各拍一張全部自選股的快照,收盤後用「該時點買進(或放空)持有到收盤」
# 的報酬評估每個策略,並和「同一時點全部自選股的平均」比較。edge=策略平均報酬-全體平均。
# 不預設任何策略有效,累積夠多樣本之後才看得出哪些有優勢。
SIGNAL_SNAPS = (30, 90, 180, 240)      # 開盤後第幾分鐘拍快照
SIGNAL_KEEP_DAYS = 90
SIGNAL_STRATS = {                       # 名稱: (方向, 條件(pct, pace, dd_hi, up_lo))
    "追強": ("long", lambda pct, pace, dd, up: pct >= 2 and pace >= 3 and dd >= -0.5),
    "拉回買": ("long", lambda pct, pace, dd, up: pct >= 2 and pace >= 3 and dd <= -2),
    "弱勢爆量": ("short", lambda pct, pace, dd, up: pct <= -2 and pace >= 3),
    "低檔反彈": ("long", lambda pct, pace, dd, up: pct <= -2 and pace >= 3 and up >= 2),
}


def record_signals(run_time, watchlist_out, regime=None):
    """每個快照時點第一輪:存每檔[現價, 漲跌%, 量能倍數, 今日高, 今日低]。13:31 之後第一輪存收盤價。"""
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    if m < SIGNAL_SNAPS[0]:
        return
    today = run_time.strftime("%Y-%m-%d")
    log = load_json_safe(SIGNAL_FILE, {}) or {}
    days = log.setdefault("days", {})
    day = days.setdefault(today, {"snaps": {}, "close": None, "regime": None})
    changed = False
    if regime and day.get("regime") != regime and not day.get("close"):
        day["regime"] = regime
        changed = True
    for sn in SIGNAL_SNAPS:
        if m >= sn and str(sn) not in day["snaps"] and m < sn + 12:
            rows = {}
            for q in watchlist_out:
                last, hi, lo = q.get("last"), q.get("high"), q.get("low")
                if _num_ok(last, hi, lo) and q["code"] in GROUP_OF:
                    rows[q["code"]] = [last, q.get("pct"), q.get("pace"), hi, lo]
            day["snaps"][str(sn)] = rows
            changed = True
    if m >= 271 and not day.get("close"):
        day["close"] = {q["code"]: q["last"] for q in watchlist_out if _num_ok(q.get("last"))}
        changed = True
    if changed:
        for d in sorted(days)[:-SIGNAL_KEEP_DAYS]:
            days.pop(d, None)
        write_json_atomic(SIGNAL_FILE, log, separators=(",", ":"))


def _signal_eval(days):
    """days: 迭代 (大盤判定, {時點: {代號: [現價, 漲跌%, 量能倍數, 今日高, 今日低]}}, {代號: 收盤價})。
    各策略的累積成績:筆數、勝率、平均報酬、同時點全體對照、edge;另依大盤強弱拆分。"""
    acc = {k: {"n": 0, "win": 0, "ret": 0.0, "base": 0.0, "by": {}} for k in SIGNAL_STRATS}
    ndays = 0
    for rg, snaps, close in days:
        if not close:
            continue
        ndays += 1
        rg = rg or "unknown"
        for sn, rows in (snaps or {}).items():
            rets = {c: (close[c] / r[0] - 1) * 100 for c, r in rows.items() if c in close and r[0]}
            if not rets:
                continue
            base = sum(rets.values()) / len(rets)
            for name, (side, cond) in SIGNAL_STRATS.items():
                sg = 1 if side == "long" else -1
                for c, r in rows.items():
                    if c not in rets or not (_num_ok(r[1], r[2]) and r[3] and r[4]):
                        continue
                    dd = (r[0] / r[3] - 1) * 100
                    up = (r[0] / r[4] - 1) * 100
                    if cond(r[1], r[2], dd, up):
                        a = acc[name]
                        x = sg * rets[c]
                        a["n"] += 1
                        a["win"] += 1 if x > 0 else 0
                        a["ret"] += x
                        a["base"] += sg * base
                        bb = a["by"].setdefault(rg, {"n": 0, "ret": 0.0, "base": 0.0})
                        bb["n"] += 1
                        bb["ret"] += x
                        bb["base"] += sg * base
    # 0.4 是這個成績單畫面上的差距門檻,不是手續費。手續費見 cost.ROUND_TRIP_PCT。門檻不改,避免「有優勢跡象」跟著變。
    out = {"days": ndays, "cost_pct": 0.4, "strats": {}}
    for name, a in acc.items():
        n = a["n"]
        row = {"side": SIGNAL_STRATS[name][0], "n": n}
        if n:
            row.update({"win": a["win"], "avg": round(a["ret"] / n, 2), "base": round(a["base"] / n, 2),
                        "edge": round((a["ret"] - a["base"]) / n, 2),
                        "by": {k: {"n": v["n"], "edge": round((v["ret"] - v["base"]) / v["n"], 2)} for k, v in a["by"].items() if v["n"]}})
        out["strats"][name] = row
    return out


def signal_stats():
    log = load_json_safe(SIGNAL_FILE, {}) or {}
    return _signal_eval((d.get("regime"), d.get("snaps"), d.get("close")) for d in (log.get("days") or {}).values())


def market_signal_stats():
    """全市場樣本(約660檔較大成交量的上市櫃股票)用同一套策略評估,每天筆數遠多於自選股,驗證速度快很多。"""
    def gen():
        for day in load_market_days().values():
            close = {c: v[0] for c, v in (day.get("close") or {}).items()}
            snaps = {sn: {c: [r[0], r[2], r[5], r[3], r[4]] for c, r in (sv.get("rows") or {}).items()} for sn, sv in (day.get("snaps") or {}).items()}
            yield day.get("regime"), snaps, close
    return _signal_eval(gen())


# ---- 全市場爆量榜(試跑)----
# 股票清單與前一交易日成交量來自證交所/櫃買中心公開資料,報價沿用同一個報價API,
# 倍數=今日累積量/(前一交易日全天量×正常已成交比例),比自選股用的20日中位數粗糙,只拿來「找出沒在自選的爆量股」。
# 試跑期只在 09:30 後第一輪掃一次,整段限時,批次之間有間隔,連續失敗就停,失敗只記錄診斷、不影響主流程。
MARKET_SNAPS = (30, 90, 180)   # 09:30、10:30、12:00 後各掃一次(試跑已確認不會被限流)
MARKET_TIME_BUDGET = 45
MARKET_MAX_TRIES = 3        # 同一個時點最多嘗試幾輪(取得清單或掃描失敗時下一輪再試)
MARKET_GAP = 0.4            # 每批之間間隔秒數,避免短時間大量請求
MARKET_MAX_FAIL = 2         # 連續失敗幾批就停(可能被限流,不要硬撐影響主流程)
MARKET_MIN_PREV = 500       # 前一交易日量低於500張的不掃
MARKET_MIN_VOL = 1000       # 今日累積量低於1000張不列入榜單
MARKET_LOG_MIN_VOL = 300    # 低於300張不存快照
MKT_KEEP_DAYS = 20
UVOL_KEEP = 20
UVOL_MIN_DAYS = 3           # 累積到3天以上才改用中位數當基準,之前用前一交易日量
MARKET_LARGE_BASE = 2000    # 基準量>=2000張算大量股,量能曲線分開校正
CALIB_MIN_N = 100           # 校正樣本至少100筆才套用
TWSE_ALL_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_ALL_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"


def _to_float(x):
    try:
        return float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None


UNIVERSE_SOURCES = (("twse", TWSE_ALL_URL, "Code", "TradeVolume"), ("tpex", TPEX_ALL_URL, "SecuritiesCompanyCode", "TradingShares"))
UNIVERSE_HLC = {"twse": ("HighestPrice", "LowestPrice", "ClosingPrice", "Name"), "tpex": ("High", "Low", "Close", "CompanyName")}   # 全市場 CDP 用
UNIVERSE_TIMEOUT = 12
UNIVERSE_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
                    "Accept": "application/json", "Accept-Encoding": "identity"}   # identity:避免櫃買回傳到一半被切斷


def load_universe(run_time, errors):
    """回傳 {代號: 前一交易日成交量(張)}。上市、上櫃各自一天只成功抓一次(存 universe.json),
    某一邊失敗下一輪只補抓失敗的那邊,不會拖累已成功的。"""
    today = run_time.strftime("%Y-%m-%d")
    cached = load_json_safe(UNIVERSE_FILE, {}) or {}
    if cached.get("date") != today or "hlc" not in cached:      # 舊格式沒有前一日高低收,重抓一次
        cached = {"date": today, "ok": {}, "stocks": {}, "hlc": {}}
    stocks, ok, changed = cached["stocks"], cached.setdefault("ok", {}), False
    hlc = cached["hlc"]
    for key, url, ck, vk in UNIVERSE_SOURCES:
        if ok.get(key):
            continue
        for attempt in range(2):
            try:
                resp = requests.get(url, headers=UNIVERSE_HEADERS, timeout=UNIVERSE_TIMEOUT)
                resp.raise_for_status()
                rows = resp.json()
                n = 0
                for r in rows if isinstance(rows, list) else []:
                    code = str(r.get(ck) or "").strip()
                    vol = _to_float(r.get(vk))
                    if re.fullmatch(r"[1-9]\d{3}", code) and vol:
                        stocks[code] = round(vol / 1000)
                        n += 1
                        hk, lk, ck_, nk = UNIVERSE_HLC[key]
                        h, l, c = (_to_float(r.get(x)) for x in (hk, lk, ck_))
                        if h and l and c:
                            hlc[code] = [h, l, c, str(r.get(nk) or "").strip()]
                if n:
                    ok[key] = n
                    changed = True
                else:
                    errors.append(f"{key} 回傳 {len(rows) if isinstance(rows, list) else type(rows).__name__} 筆但沒有可用資料,欄位: {sorted(rows[0].keys()) if isinstance(rows, list) and rows else '-'}")
                break
            except (requests.RequestException, ValueError) as e:
                if attempt == 1:
                    errors.append(f"{key} 失敗: {str(e)[:120]}")
    if changed:
        write_json_atomic(UNIVERSE_FILE, cached, separators=(",", ":"))
    if len(ok) == len(UNIVERSE_SOURCES):
        update_universe_vol(run_time, stocks)
    return stocks, ok


def load_market_days():
    out = {}
    if os.path.isdir(MARKET_DIR):
        for fn in sorted(os.listdir(MARKET_DIR)):
            if fn.endswith(".json"):
                d = load_json_safe(os.path.join(MARKET_DIR, fn), None)
                if isinstance(d, dict):
                    out[fn[:-5]] = d
    return out


def update_universe_vol(run_time, stocks):
    """上市櫃兩邊都取得後,每天把『前一交易日成交量』存一份(內容和上一份完全相同代表沒有新交易日,略過),保留最近20份。"""
    today = run_time.strftime("%Y-%m-%d")
    uv = load_json_safe(UVOL_FILE, {}) or {}
    days = uv.setdefault("days", {})
    snap = {c: v for c, v in stocks.items() if v >= 200}
    if today in days or (days and days[max(days)] == snap):
        return
    days[today] = snap
    for d in sorted(days)[:-UVOL_KEEP]:
        days.pop(d, None)
    write_json_atomic(UVOL_FILE, uv, separators=(",", ":"))


def volume_baselines(uni):
    """每檔量能基準:有3天以上自己累積的成交量就用中位數,否則用前一交易日量。回傳 ({代號: 基準}, 累積天數)。"""
    days = (load_json_safe(UVOL_FILE, {}) or {}).get("days") or {}
    hist = {}
    for d in days.values():
        for c, v in d.items():
            hist.setdefault(c, []).append(v)
    base = {}
    for c, prev in uni.items():
        lst = hist.get(c) or []
        base[c] = _median(lst) if len(lst) >= UVOL_MIN_DAYS else prev
    return base, len(days)


def market_calibration(pooled):
    """用已累積的全市場快照+當天收盤量,校正內建量能曲線:每個時點、大/小量股各一個倍率。
    回傳 (倍率字典, 診斷)。誤差=預測全天量與實際全天量的中位數對數誤差,err1<err0 代表校正有變準。"""
    groups = {}
    for day in load_market_days().values():
        close = day.get("close") or {}
        for sn, sv in (day.get("snaps") or {}).items():
            m = sv.get("m")
            for code, r in (sv.get("rows") or {}).items():
                c = close.get(code)
                if not (c and m and r[1] >= MARKET_MIN_VOL and c[1] >= MARKET_MIN_VOL):
                    continue
                f0 = frac_for(code, m, {}, pooled)
                groups.setdefault((sn, "L" if r[6] >= MARKET_LARGE_BASE else "S"), []).append((f0, r[1] / c[1]))
    scale, diag = {}, {}
    for (sn, bk), lst in groups.items():
        n = len(lst)
        sc = _median([o / f for f, o in lst]) if n >= CALIB_MIN_N else 1.0
        e0 = _median([abs(math.log(f / o)) for f, o in lst])
        e1 = _median([abs(math.log(f * sc / o)) for f, o in lst])
        scale.setdefault(sn, {})[bk] = round(sc, 3)
        diag.setdefault(sn, {})[bk] = {"n": n, "scale": round(sc, 3), "err0": round(e0, 3), "err1": round(e1, 3)}
    return scale, diag


def save_market_snapshot(run_time, sn, m, rows, regime):
    os.makedirs(MARKET_DIR, exist_ok=True)
    today = run_time.strftime("%Y-%m-%d")
    path = os.path.join(MARKET_DIR, today + ".json")
    day = load_json_safe(path, {}) or {}
    day.setdefault("snaps", {})[str(sn)] = {"m": round(m, 1), "rows": rows}
    if regime:
        day["regime"] = regime
    write_json_atomic(path, day, separators=(",", ":"))
    for fn in sorted(os.listdir(MARKET_DIR))[:-MKT_KEEP_DAYS]:
        try:
            os.remove(os.path.join(MARKET_DIR, fn))
        except OSError:
            pass


def close_market(run_time):
    """13:31 之後第一輪:把今天快照出現過的股票抓一次收盤價與全天量(約15秒),用來評估策略與校正量能曲線。"""
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    if m < 271:
        return
    path = os.path.join(MARKET_DIR, run_time.strftime("%Y-%m-%d") + ".json")
    day = load_json_safe(path, None)
    if not isinstance(day, dict) or day.get("close") or day.get("close_tries", 0) >= 2:
        return
    day["close_tries"] = day.get("close_tries", 0) + 1
    codes = sorted({c for sv in day.get("snaps", {}).values() for c in sv.get("rows", {})})
    t0, close = time.time(), {}
    for code, row in _sj_rows(codes).items():     # 永豐先抓,剩下的鉅亨補
        if _num_ok(row.get("6"), row.get("200013")):
            close[code] = [row["6"], row["200013"]]
    codes_left = [c for c in codes if c not in close]
    for i in range(0, len(codes_left), 50):
        if time.time() - t0 > MARKET_TIME_BUDGET:
            break
        try:
            resp = requests.get(CNYES_QUOTE_URL.format(codes=",".join(f"TWS:{c}:STOCK" for c in codes_left[i:i + 50])), headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            rows = resp.json().get("data", [])
        except (requests.RequestException, ValueError):
            break
        for row in rows:
            raw = str(row.get("0") or "")
            code = row.get("200010") or (raw.split(":")[1] if raw.count(":") >= 2 else raw)
            if _num_ok(row.get("6"), row.get("200013")):
                close[code] = [row["6"], row["200013"]]
        time.sleep(MARKET_GAP)
    if len(close) >= 0.8 * len(codes):
        day["close"] = close
    write_json_atomic(path, day, separators=(",", ":"))


def scan_market(run_time, watch_codes, regime=None):
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    sn = next((x for x in MARKET_SNAPS if x <= m < x + 12), None)
    if sn is None:
        return
    today = run_time.strftime("%Y-%m-%d")
    log = load_json_safe(MARKET_FILE, {}) or {}
    if log.get("date") != today:
        log = {"date": today, "scans": {}, "tries": {}}
    prev = log["scans"].get(str(sn))
    if (prev and not (prev.get("diag") or {}).get("partial")) or log.setdefault("tries", {}).get(str(sn), 0) >= MARKET_MAX_TRIES:
        return
    log["tries"][str(sn)] = log["tries"].get(str(sn), 0) + 1
    errors = []
    t_u = time.time()
    uni, uni_ok = load_universe(run_time, errors)
    diag = {"universe": len(uni), "partial": len(uni_ok) < len(UNIVERSE_SOURCES), "errors": errors, "try": log["tries"][str(sn)], "universe_seconds": round(time.time() - t_u, 1)}
    t0 = time.time()      # 掃描預算從取得股票清單之後才開始算
    items = []
    if uni:
        codes = [c for c, v in uni.items() if v >= MARKET_MIN_PREV]
        _per, pooled = load_curves()
        base, base_days = volume_baselines(uni)
        scale, calib = market_calibration(pooled)
        sc_now = scale.get(str(sn), {})
        diag.update({"baseline_days": base_days, "calib": calib.get(str(sn))})
        snap_rows = {}
        n_rows = n_batch_fail = streak = 0

        def take(rows):
            nonlocal n_rows
            for row in rows:
                raw = str(row.get("0") or "")
                code = row.get("200010") or (raw.split(":")[1] if raw.count(":") >= 2 else raw)   # "0"欄位是 TWS:2330:STOCK,股票清單用 2330
                vol, last, prev = row.get("200013"), row.get("6"), base.get(code)
                if not (_num_ok(vol, last) and prev) or vol < MARKET_LOG_MIN_VOL:
                    continue
                f = frac_for(code, m, {}, pooled) * sc_now.get("L" if prev >= MARKET_LARGE_BASE else "S", 1.0)
                pace = round(vol / (prev * max(f, 0.003)), 2)
                hi, lo = row.get("12"), row.get("13")
                if _num_ok(hi, lo):
                    snap_rows[code] = [last, int(vol), row.get("56"), hi, lo, pace, int(prev)]
                if vol < MARKET_MIN_VOL:
                    continue
                n_rows += 1
                items.append({"code": code, "name": row.get("200009") or code, "last": last, "pct": row.get("56"),
                              "vol": vol, "prev": prev, "pace": pace, "in_watch": code in watch_codes})

        sj = _sj_rows(codes)                      # 永豐一次 500 檔,全市場幾秒內抓完
        take(sj.values())
        diag["sj_rows"] = len(sj)
        codes_all, codes = codes, [c for c in codes if c not in sj]   # 剩下的才用鉅亨
        for i in range(0, len(codes), 50):
            if time.time() - t0 > MARKET_TIME_BUDGET:
                errors.append(f"超過 {MARKET_TIME_BUDGET} 秒預算,鉅亨只補了前 {i} 檔")
                break
            batch = [f"TWS:{c}:STOCK" for c in codes[i:i + 50]]
            try:
                resp = requests.get(CNYES_QUOTE_URL.format(codes=",".join(batch)), headers=HEADERS, timeout=TIMEOUT)
                resp.raise_for_status()
                rows = resp.json().get("data", [])
            except (requests.RequestException, ValueError) as e:
                n_batch_fail += 1
                streak += 1
                if len(errors) < 5:
                    errors.append(f"報價批次失敗: {str(e)[:100]}")
                if streak >= MARKET_MAX_FAIL:
                    errors.append("連續失敗,中止掃描")
                    break
                time.sleep(MARKET_GAP)
                continue
            streak = 0
            time.sleep(MARKET_GAP)
            take(rows)
        diag.update({"codes": len(codes_all), "rows": n_rows, "batch_fail": n_batch_fail})
    items.sort(key=lambda x: -x["pace"])
    if uni and snap_rows:
        save_market_snapshot(run_time, sn, m, snap_rows, regime)
    diag["seconds"] = round(time.time() - t0, 1)
    if items or log["tries"][str(sn)] >= MARKET_MAX_TRIES:
        # 上市或上櫃只取得一邊(partial)時照樣顯示,但下一輪還會再試,補齊另一邊
        log["scans"][str(sn)] = {"as_of": run_time.strftime("%H:%M"), "items": items[:40], "diag": diag}
    else:
        log["last_diag"] = diag      # 沒掃到東西,先不算完成,下一輪再試
    write_json_atomic(MARKET_FILE, log, separators=(",", ":"))


LIVE_KEEP = 40          # 每輪全市場榜保留前幾名


def scan_live(run_time, watch_codes):
    """每一輪都用永豐快照掃一次全市場(一次 500 檔,約幾秒),結果存在 market_scan.json 的 "live"。
    09:30/10:30/12:00 的固定快照照舊保留(給策略驗證與量能校正用),這裡只負責「盤中隨時看」。
    沒有永豐(沒金鑰、登入失敗)就跳過,網頁會自動顯示最近一次固定掃描。
    回傳這一輪的全市場資料給 market.py(全市場雷達)用,不用再抓一次:
    {"rows": 永豐快照列, "uni": 前一日量, "hlc": 前一日高低收, "pace": {代號: 量能倍數}};沒有資料回傳 None。"""
    if sjquote is None:
        return None
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    if m < 1 or m > 276:
        return None
    today = run_time.strftime("%Y-%m-%d")
    errors = []
    t0 = time.time()
    uni, _ok = load_universe(run_time, errors)
    if not uni:
        return None
    codes = [c for c, v in uni.items() if v >= MARKET_MIN_PREV]
    _per, pooled = load_curves()
    base, _days = volume_baselines(uni)
    scale, _calib = market_calibration(pooled)
    sn = max([x for x in MARKET_SNAPS if x <= m], default=MARKET_SNAPS[0])   # 量能校正用最近的固定時點
    sc_now = scale.get(str(sn), {})
    rows = {c: r for c, r in _sj_rows(codes).items() if not is_stale_day(r, today)}
    if not rows:
        return None
    items, paces = [], {}
    for code, row in rows.items():
        vol, last, prev = row.get("200013"), row.get("6"), base.get(code)
        if not (_num_ok(vol, last) and prev):
            continue
        f = frac_for(code, m, {}, pooled) * sc_now.get("L" if prev >= MARKET_LARGE_BASE else "S", 1.0)
        pace = paces[code] = round(vol / (prev * max(f, 0.003)), 2)
        if vol < MARKET_MIN_VOL:
            continue
        items.append({"code": code, "name": row.get("200009") or code, "last": last, "pct": row.get("56"),
                      "vol": vol, "prev": prev, "pace": pace, "in_watch": code in watch_codes})
    items.sort(key=lambda x: -x["pace"])
    log = load_json_safe(MARKET_FILE, {}) or {}
    if log.get("date") != today:
        log = {"date": today, "scans": {}, "tries": {}}
    log["live"] = {"as_of": run_time.strftime("%H:%M"), "items": items[:LIVE_KEEP], "src": "sj",
                   "diag": {"codes": len(codes), "sj_rows": len(rows), "rows": len(items), "seconds": round(time.time() - t0, 1)}}
    if m <= 271:
        write_json_atomic(MARKET_FILE, log, separators=(",", ":"))
    return {"rows": rows, "uni": uni, "hlc": (load_json_safe(UNIVERSE_FILE, {}) or {}).get("hlc") or {}, "pace": paces}


def dump_fields(all_rows, run_time):
    """每天存一次幾檔報價的原始欄位,用來查有沒有內盤/外盤等可用欄位。"""
    today = run_time.strftime("%Y-%m-%d")
    if (load_json_safe(FIELDS_FILE, {}) or {}).get("date") == today:
        return
    keys = ("TWS:TSE01:INDEX", "TWS:2455:STOCK", "TWS:2379:STOCK", "TWS:0050:STOCK")
    out = {"date": today, "rows": {k: all_rows[k] for k in keys if k in all_rows}, "probe_7781": probe_emerging("7781")}
    write_json_atomic(FIELDS_FILE, out)


EMERGING_PROBES = (   # 興櫃股(例:7781昕力資)在 TWS:xxxx:STOCK 抓不到,試幾種可能的代碼寫法與官方來源,一天試一次
    ("cnyes", "TWG:{c}:STOCK"), ("cnyes", "TWO:{c}:STOCK"), ("cnyes", "TWE:{c}:STOCK"), ("cnyes", "TWS:{c}:EMERGING"),
    ("tpex", "https://www.tpex.org.tw/openapi/v1/tpex_esb_latest_statistics"),
    ("mis", "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=otc_{c}.tw&json=1&delay=0"),
)


def probe_emerging(code):
    """回傳每個來源有沒有拿到這檔的價格(含原始片段),之後挑一個能用的正式接上。任何錯誤都只記錄。"""
    res = []
    for kind, tpl in EMERGING_PROBES:
        item = {"src": kind, "q": tpl.format(c=code)}
        try:
            if kind == "cnyes":
                r = requests.get(CNYES_QUOTE_URL.format(codes=tpl.format(c=code)), headers=HEADERS, timeout=6)
                rows = (r.json() or {}).get("data") or []
                item.update({"http": r.status_code, "n": len(rows), "last": rows[0].get("6") if rows else None,
                             "sample": json.dumps(rows[0], ensure_ascii=False)[:300] if rows else None})
            else:
                r = requests.get(tpl.format(c=code), headers=UNIVERSE_HEADERS, timeout=10)
                txt = r.text
                i = txt.find(code)
                item.update({"http": r.status_code, "len": len(txt), "found": i >= 0,
                             "sample": txt[max(0, i - 150):i + 350] if i >= 0 else txt[:200]})
        except Exception as e:  # noqa: BLE001
            item["err"] = f"{type(e).__name__}: {str(e)[:100]}"
        res.append(item)
    return res


def focus_first(run_time):
    """今天每檔「第一次達標」的時間與價格,網頁用來顯示『發現後漲跌』。"""
    log = load_json_safe(FOCUS_FILE, {}) or {}
    day = (log.get("days") or {}).get(run_time.strftime("%Y-%m-%d")) or {}
    return {c: {"t": pk["t"][11:16], "price": pk["price"], "pct": pk.get("pct")} for c, pk in (day.get("picks") or {}).items()}


def _avg_daily_volume(official_bars, code, today):
    bars = [b for b in (official_bars.get(code) or []) if b.get("d") and b["d"] < today and _num_ok(b.get("v")) and b["v"] > 0]
    bars = bars[-OPEN_AVG_DAYS:]
    if len(bars) < 5:
        return None
    vs = sorted(b["v"] for b in bars)
    return vs[len(vs) // 2]   # 用中位數,避免被前幾天的爆量日拉高基準


def compute_opening_alerts(run_time, watchlist_out, official):
    """回傳 (輸出給網頁的字典, 要存進歷史檔的狀態字典)。09:31 之後不再更新,只把已記錄的名單原樣回傳。"""
    today = run_time.strftime("%Y-%m-%d")
    state = {}
    prev_pt = None
    try:
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                ex = json.load(f)
            if ex.get("date") == today:
                state = ex.get("opening") or {}
                pts = [p for p in (ex.get("points") or []) if p.get("wlv")]
                prev_pt = pts[-1] if pts else None
    except (json.JSONDecodeError, OSError):
        state = {}
    m = (run_time - run_time.replace(hour=9, minute=0, second=0, microsecond=0)).total_seconds() / 60
    active = OPENING_START_MIN < m <= OPENING_END_MIN
    curves_per, curves_pooled = load_curves()
    # 全天量能倍數:每一檔都算(網頁「今日焦點」用),不只開盤半小時
    if m > 2:
        _bars_all = (official or {}).get("bars") or {}
        for q in watchlist_out:
            vol_ = q.get("volume")
            avg_ = _avg_daily_volume(_bars_all, q["code"], today)
            if _num_ok(vol_) and vol_ >= OPEN_MIN_VOL and avg_:
                q["pace"] = round(vol_ / (avg_ * frac_for(q["code"], m, curves_per, curves_pooled)), 2)
    if active:
        bars = (official or {}).get("bars") or {}
        pm = None
        if prev_pt:
            try:
                pt = datetime.fromisoformat(prev_pt["t"])
                pm = (pt - run_time.replace(hour=9, minute=0, second=0, microsecond=0)).total_seconds() / 60
            except (ValueError, KeyError, TypeError):
                pm = None
        for q in watchlist_out:
            code, vol = q["code"], q.get("volume")
            if not _num_ok(vol) or vol < OPEN_MIN_VOL:
                continue
            avg = _avg_daily_volume(bars, code, today)
            exp = (avg * frac_for(code, m, curves_per, curves_pooled)) if avg else None
            if not exp:
                continue
            pace = vol / exp
            burst = None
            if prev_pt and pm is not None and pm >= 0 and m - pm >= 2:
                pv = (prev_pt.get("wlv") or {}).get(code)
                if _num_ok(pv) and vol >= pv:
                    e5 = avg * (frac_for(code, m, curves_per, curves_pooled) - frac_for(code, pm, curves_per, curves_pooled))
                    burst = (vol - pv) / e5 if e5 > 0 else None
            pct = q.get("pct")
            cur = {"pace": round(pace, 2), "burst": round(burst, 2) if burst is not None else None}
            st = state.get(code)
            if pace >= OPEN_PACE_ALERT or st:
                if not st:
                    st = {"first_t": run_time.strftime("%H:%M"), "peak_pace": 0}
                if pace >= st.get("peak_pace", 0):
                    st["peak_pace"] = round(pace, 2)
                    st["peak_t"] = run_time.strftime("%H:%M")
                st.update({"pace": cur["pace"], "burst": cur["burst"], "pct": pct, "last": q.get("last"),
                           "vol": vol, "avg": round(avg), "name": q["name"], "t": run_time.strftime("%H:%M")})
                if pace >= OPEN_PACE_ALERT:
                    st["hot_now"] = True
                else:
                    st["hot_now"] = False
                state[code] = st
    items = []
    for code, st in state.items():
        pct = st.get("pct")
        if pct is None or abs(pct) < OPEN_FLAT_PCT:
            side = "flat"
        else:
            side = "in" if pct > 0 else "out"
        items.append({"code": code, "name": st.get("name"), "side": side, "pace": st.get("pace"), "peak_pace": st.get("peak_pace"),
                      "burst": st.get("burst"), "pct": pct, "last": st.get("last"), "vol": st.get("vol"), "avg": st.get("avg"),
                      "first_t": st.get("first_t"), "peak_t": st.get("peak_t"), "hot_now": bool(st.get("hot_now")),
                      "strong": (st.get("peak_pace") or 0) >= OPEN_PACE_STRONG})
    items.sort(key=lambda x: -(x["peak_pace"] or 0))
    out = {"active": active, "window": "09:00-09:30", "as_of": run_time.strftime("%H:%M"), "items": items[:30]}
    return out, state


# ---- 盤中多空判斷(公式在 bias.py,回測在 daytrade_lab.py 的 score_* 規則)----
BIAS_ORB_MIN = 15          # 09:15 後才有開盤區間
BIAS_ORB_LATE = 25         # 09:25 之後才第一次抓到就不記開盤區間
BIAS_FROM, BIAS_TO = 15, 210   # 09:15 ~ 12:30 才給新進場方向(跟回測一致)
BIAS_FRESH_MIN = 10        # 觸發後幾分鐘內算「剛觸發」;回測是觸發後下一根(5 分鐘)開盤進場,再晚就不是同一個情況
BIAS_PACE_DAYS, BIAS_PACE_MIN_DAYS = 20, 5   # 和 daytrade_lab.PACE_DAYS / PACE_MIN_DAYS 一致
BIAS_VWAP_LAG = 14         # 均價線方向:跟大約 15 分鐘前比
DAYTRADE_FILE = os.path.join(DATA_DIR, "daytrade.json")
BIAS_LOG_FILE = os.path.join(DATA_DIR, "bias_log.json")   # 每天盤中觸發紀錄,永久保存,收盤後由 daytrade_lab.py 算實際成績
K1M_CACHE_FILE = os.path.join(DATA_DIR, "k1m_today.json")  # 永豐今天的 1 分K 暫存(只放在盤中迴圈那台機器上,不進 repo)
K5_BUDGET_SECONDS = 40     # 每一輪抓 1 分K 最多花幾秒,沒抓完的下一輪繼續
K5_SETTLE_SEC = 30         # 一根 5 分K 結束後等幾秒才算收完(最後一分鐘的 1 分K 要一點時間才查得到)
K5_LATE_SEC = 150         # 1 分K 晚到最多等幾秒
SCORE_FROM_T, SCORE_TO_T = "09:15", "12:30"   # 和 daytrade_lab.SCORE_FROM / SCORE_TO 一致:只在這段的 5 分K 找進場點


def _hm(m):
    return f"{int(m) // 60:02d}:{int(m) % 60:02d}"


def _k5_ready(rows, done_end, sec, end_label):
    """實際收完到開盤後第幾分鐘。1 分K 晚到時不能把缺一截的 5 分K 當成收完(會用錯的收盤價觸發),
    先算到上一根,下一輪重抓;過了 K5_LATE_SEC 還是沒有,就是冷門股那幾分鐘真的沒成交。"""
    last = max((r[0] for r in rows), default=540) - 540 + (0 if end_label else 1)
    if last >= done_end or sec >= done_end * 60 + K5_LATE_SEC:
        return done_end
    return done_end - 5                                # 更早的根早就收完了,不管最後一筆成交在哪


def load_k5(run_time, codes):
    """永豐今天的 1 分K 組成 5 分K:{代號: (已收完的 5 分K list, 下一根(還在走)的開盤價或 None, 全部 1 分K 量合計)}。
    只有出現新的「收完的 5 分K」時才重抓(其他輪沿用暫存),沒有永豐、還沒有收完的根就回傳 {}。"""
    if sjquote is None or not codes:
        return {}
    today = run_time.strftime("%Y-%m-%d")
    sec = (run_time - _day_start(run_time)).total_seconds()
    done_end = int((sec - K5_SETTLE_SEC) // 300) * 5     # 已收完的最後一根結束在開盤後第幾分鐘
    if done_end <= 0:
        return {}
    done_end = min(done_end, 270)
    cache = load_json_safe(K1M_CACHE_FILE, {}) or {}
    if cache.get("date") != today:
        cache = {"date": today, "rows": {}, "upto": {}}
    need = [c for c in codes if cache["upto"].get(c, -1) < done_end]
    if need:
        try:
            got = sjquote.kbars_1m(need, today, budget=K5_BUDGET_SECONDS)
        except Exception as e:  # noqa: BLE001  1 分K 是加分資料,失敗就退回快照算法
            print(f"[警告] 永豐 1 分K 失敗,多空判斷改用快照: {type(e).__name__}: {str(e)[:120]}")
            got = {}
        lab = sjquote.guess_end_label(got)
        for c, rows in got.items():
            cache["rows"][c], cache["upto"][c] = rows, max(cache["upto"].get(c, 0), _k5_ready(rows, done_end, sec, lab))
        if got:
            write_json_atomic(K1M_CACHE_FILE, cache, separators=(",", ":"))
    end_label = sjquote.guess_end_label(cache["rows"])
    out = {}
    for c in codes:
        rows, upto = cache["rows"].get(c), cache["upto"].get(c)
        if not rows or not upto:
            continue
        bars = sjquote.to_5m(rows, end_label)
        cut = _hm(9 * 60 + upto - 5)                       # 最後一根收完的開始時間
        done = [b for b in bars if b["t"] <= cut]
        nxt = next((b["o"] for b in bars if b["t"] > cut), None)
        out[c] = (done, nxt, sum(r[5] for r in rows))
    return out


def _vwap_of(amt, vol):
    """累積成交金額(億)÷ 累積量(張)= 當日均價。"""
    return amt * 1e8 / (vol * 1000) if _num_ok(amt, vol) and amt > 0 and vol > 0 else None


def _approx_vwap(pts, code, open_price):
    """報價沒有成交金額時,用每輪快照估當日均價:每段新增量 × (上一輪價 + 這一輪價)/2。
    pts 要按時間排好;第一段用開盤價當起點。5 分鐘一個點,只是近似值。"""
    pv = vv = 0.0
    prev_p, prev_v = open_price, 0.0
    for p in pts:
        last, vol = (p.get("wl") or {}).get(code), (p.get("wlv") or {}).get(code)
        if not _num_ok(last, vol) or vol < prev_v:
            continue
        ref = (prev_p + last) / 2 if _num_ok(prev_p) else last
        pv += (vol - prev_v) * ref
        vv += vol - prev_v
        prev_p, prev_v = last, vol
    return pv / vv if vv > 0 else None


def bias_rules():
    """回測結果:每條分數類規則(bias.RULE_SIDE)的停損停利與是否站得住。"""
    rules = ((load_json_safe(DAYTRADE_FILE, {}) or {}).get("rules") or {})
    out = {}
    for k in bias.RULE_SIDE:
        r = rules.get(k) or {}
        b = r.get("best") or {}
        out[k] = {"name": r.get("name"), "holds": bool(r.get("holds")), "stop": b.get("stop"), "target": b.get("target"),
                  "test_avg": (b.get("test") or {}).get("avg"), "test_n": (b.get("test") or {}).get("n")}
    return out


def same_time_pace(code, m, today, vol, curves, official_bars):
    """量能倍數,算法和回測(daytrade_lab._pace)一樣:今天累積量 ÷ 前 20 天「同一時間」累積量的中位數。
    前幾天同一時間的累積量 = 那天的量能曲線(volume_curve.json,累積量占全天比例)× 那天正式日K的全天量。
    少於 5 天回傳 None,呼叫端退回原本的量能倍數。"""
    if not _num_ok(vol) or vol <= 0:
        return None
    vbar = {b["d"]: b.get("v") for b in (official_bars.get(code) or []) if b.get("d")}
    base = []
    for d in sorted(curves)[::-1]:
        fr = (curves.get(d) or {}).get(code)
        if d >= today or not isinstance(fr, list) or len(fr) != len(CURVE_GRID) or not _num_ok(vbar.get(d)):
            continue
        base.append(_interp([(0, 0.0)] + list(zip(CURVE_GRID, fr)), min(m, 270)) * vbar[d])
        if len(base) >= BIAS_PACE_DAYS:
            break
    base = sorted(x for x in base if x > 0)
    if len(base) < BIAS_PACE_MIN_DAYS:
        return None
    return vol / base[len(base) // 2]


def log_bias_day(hist):
    """把一天的觸發紀錄(intraday_history.json 的 bias_state)存進 data/bias_log.json。已經存過的那天不覆蓋。
    收盤後 daytrade_lab.py 會呼叫;隔天盤中換日時 update_history 也會呼叫一次,收盤後排程沒跑也不會漏掉。
    回傳是否新寫入。"""
    d, state = (hist or {}).get("date"), (hist or {}).get("bias_state") or {}
    trig = [{"code": code, "rule": rk, "side": bias.RULE_SIDE.get(rk) if bias else None, "t": tg.get("t"), "m": tg.get("m"),
             "price": tg.get("price"), "score": tg.get("score"), "src": tg.get("src", "snap"), "late": bool(tg.get("late"))}
            for code, st in state.items() for rk, tg in (st.get("trig") or {}).items()]
    if not d or not trig:
        return False
    log = load_json_safe(BIAS_LOG_FILE, {}) or {}
    days = log.setdefault("days", {})
    if d in days:
        return False
    days[d] = {"rules": hist.get("bias_rules") or {}, "trig": sorted(trig, key=lambda x: (x["t"] or "", x["code"], x["rule"])),
               "evaluated": False}
    write_json_atomic(BIAS_LOG_FILE, log, separators=(",", ":"))
    return True


def _idx_near(pts, ts):
    """歷史點裡離 ts(epoch 秒)最近的那一輪加權指數;前後 3 分鐘內都沒有就回傳 None。"""
    best = None
    for p in pts:
        v = (p.get("idx") or {}).get("TWS:TSE01:INDEX")
        try:
            p_ts = datetime.fromisoformat(p["t"]).timestamp()
            gap = abs(p_ts - ts)
        except (ValueError, KeyError, TypeError):
            continue
        if _num_ok(v) and gap <= 180 and p_ts <= ts + 30 and (best is None or gap < best[0]):   # 不用 K 棒收盤之後的指數
            best = (gap, v)
    return best[1] if best else None


def _bias_bars(run_time, q, k, st, ctx):
    """用已收完的 5 分K 逐根判斷規則,條件、時間窗、進場價都和回測 daytrade_lab.score_series / evaluate_live 一樣:
    只看 09:15~12:30 開始的根、這根收盤判斷、下一根開盤進場。已經判斷過的根不重算(st["k5_t"] 記到哪一根)。"""
    bars, nxt, ksum = k
    code, pc = q["code"], q["prev_close"]
    vws = bias.vwap_series(bars)
    orb_hi, orb_lo = bias.orb_range(bars)
    vol = q.get("volume")
    unit = 10 ** round(math.log10(vol / ksum)) if _num_ok(vol) and vol > 0 and ksum > 0 else 1   # 1 分K 量的單位(張/股)換成和快照一樣
    if "k5_t" not in st:
        st["armed"] = {}          # 這一檔今天第一次用 5 分K(或從快照算法切過來):從第一根重算 armed
    day0 = _day_start(run_time)
    cum, hi, lo = 0.0, None, None
    for i, b in enumerate(bars):
        cum += b["v"] * unit
        hi = b["h"] if hi is None else max(hi, b["h"])
        lo = b["l"] if lo is None else min(lo, b["l"])
        if b["t"] <= st.get("k5_t", ""):
            continue
        st["k5_t"] = b["t"]
        if not SCORE_FROM_T <= b["t"] <= SCORE_TO_T:
            continue
        end_m = int(b["t"][:2]) * 60 + int(b["t"][3:]) + 5 - 9 * 60   # 這根收盤是開盤後第幾分鐘
        mkt = _idx_near(ctx["pts"], (day0 + timedelta(minutes=end_m)).timestamp())
        tpc = ctx["tse"].get("prev_close")
        others = [cl[b["t"]] / ctx["pc"][c] * 100 - 100 for c, cl in ctx["kclose"].items()
                  if c != code and GROUP_OF.get(c) and GROUP_OF.get(c) == GROUP_OF.get(code) and b["t"] in cl and ctx["pc"].get(c)]
        f = {"last": b["c"], "prev_close": pc, "vwap": vws[i], "vwap_prev": vws[i - 3] if i >= 3 else None,
             "orb_hi": orb_hi, "orb_lo": orb_lo,
             "pace": same_time_pace(code, end_m, ctx["today"], cum, ctx["curves"], ctx["off_bars"]),
             "day_hi": hi, "day_lo": lo,
             "mkt_pct": (mkt / tpc - 1) * 100 if _num_ok(mkt, tpc) and tpc else None, "mkt_last": mkt, "mkt_open": ctx["tse_open"],
             "grp_pct": sum(others) / len(others) if others else None,
             "up_lim": q.get("upper_limit"), "lo_lim": q.get("lower_limit"), "bar_hi": b["h"], "bar_lo": b["l"]}
        hits, st["armed"] = bias.rule_hits(f, st.get("armed") or {})
        if not hits:
            continue
        sc = bias.score(f)["score"]
        entry = bars[i + 1]["o"] if i + 1 < len(bars) else (nxt or b["c"])   # 回測:下一根開盤價進場
        for rk in sorted(hits):      # set 沒有固定順序,不排序的話同時觸發時顯示哪條(和停利價)每次跑都可能不同
            if rk not in st["trig"]:
                # t 存這根的開始時間:收盤後 evaluate_live 用「t 之後的下一根」進場,跟回測同一根
                late = (run_time - (day0 + timedelta(minutes=end_m))).total_seconds() > BIAS_FRESH_MIN * 60
                st["trig"][rk] = {"t": b["t"], "m": end_m, "price": entry, "score": sc, "src": "k5", "close_t": _hm(9 * 60 + end_m),
                                  "late": late}     # 系統晚接上後才補算到的觸發,當時沒人能照著做,不算進盤中實際成績
    return orb_hi, orb_lo


def compute_bias(run_time, indices_out, watchlist_out, official=None, k5=None):
    """每檔自選股(不含ETF)的多空分數與規則觸發,給網頁「多空判斷」區塊。要在 update_history 之後呼叫。
    規則條件和回測共用 bias.rule_hits();每條規則每天只記「第一次觸發」的時間和價格(存在 intraday_history.json
    的 bias_state),停損停利用觸發價算,觸發超過 BIAS_FRESH_MIN 分鐘就標成「不追」,和回測的進場時機一致。
    k5 = load_k5() 的結果:有永豐 5 分K 的股票,規則觸發改用真實 5 分K 逐根判斷(和回測同一套資料);
    沒有的才用每輪快照近似。畫面上的「目前分數」一律用最新快照。"""
    if bias is None:
        return None
    k5 = {c: v for c, v in (k5 or {}).items() if v and v[0] and bias.orb_range(v[0])}
    today = run_time.strftime("%Y-%m-%d")
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    active = BIAS_FROM <= m <= BIAS_TO
    hist = load_json_safe(HISTORY_FILE, {}) or {}
    if hist.get("date") != today:
        hist = {}
    pts = hist.get("points") or []
    cut = run_time.timestamp() - BIAS_VWAP_LAG * 60
    prev_pt = None
    for p in pts:
        try:
            if datetime.fromisoformat(p["t"]).timestamp() <= cut:
                prev_pt = p
        except (ValueError, KeyError, TypeError):
            continue
    last_pt = pts[-2] if len(pts) >= 2 else None   # 上一輪(最後一筆是這一輪自己)
    orb = hist.get("orb") or {}
    state = hist.get("bias_state") or {}
    tse = next((q for q in indices_out if q["code"] == "TWS:TSE01:INDEX"), {})
    tse_open = tse.get("open") or next((p["idx"].get("TWS:TSE01:INDEX") for p in pts if (p.get("idx") or {}).get("TWS:TSE01:INDEX")), None)
    by_grp = {}
    for q in watchlist_out:
        g = GROUP_OF.get(q["code"])
        if g and _num_ok(q.get("pct")):
            by_grp.setdefault(g, []).append((q["code"], q["pct"]))
    curves = (load_json_safe(CURVE_FILE, {}) or {}).get("days") or {}
    off_bars = (official or {}).get("bars") or {}
    rules = bias_rules()
    hist.setdefault("bias_rules", {k: {x: v[x] for x in ("holds", "stop", "target")} for k, v in rules.items()})   # 當天用的參數,算實際成績時用
    items, pace_src, bar_src = [], {"same_time": 0, "fallback": 0}, {"k5": 0, "snap": 0}
    ctx = {"pts": pts, "tse": tse, "tse_open": tse_open, "today": today, "curves": curves, "off_bars": off_bars,
           "pc": {q["code"]: q.get("prev_close") for q in watchlist_out if _num_ok(q.get("prev_close"))},
           "kclose": {c: {b["t"]: b["c"] for b in v[0]} for c, v in k5.items()}}
    for q in watchlist_out:
        code = q["code"]
        if code.startswith("00") or not _num_ok(q.get("last"), q.get("prev_close")):
            continue
        others = [p for c, p in by_grp.get(GROUP_OF.get(code), []) if c != code]
        vw = _vwap_of(q.get("amt"), q.get("volume"))
        if vw:
            vp = _vwap_of(*(((prev_pt or {}).get(k) or {}).get(code) for k in ("wla", "wlv"))) if prev_pt else None
        else:
            vw = _approx_vwap(pts, code, q.get("open"))
            vp = _approx_vwap(pts[:pts.index(prev_pt) + 1], code, q.get("open")) if prev_pt else None
        pace = same_time_pace(code, m, today, q.get("volume"), curves, off_bars)
        pace_src["same_time" if pace is not None else "fallback"] += 1
        if pace is None:
            pace = q.get("pace")
        st = state.setdefault(code, {"armed": {}, "trig": {}})
        if code in k5:
            orb[code] = list(_bias_bars(run_time, q, k5[code], st, ctx))   # 開盤區間也換成 09:00-09:15 真實 5 分K 的高低
            bar_src["k5"] += 1
        o = orb.get(code) or [None, None]
        prev_last = ((last_pt or {}).get("wl") or {}).get(code)
        band = [x for x in (prev_last, q["last"]) if _num_ok(x)]
        f = {"last": q["last"], "prev_close": q["prev_close"], "vwap": vw, "vwap_prev": vp, "orb_hi": o[0], "orb_lo": o[1],
             "pace": pace, "day_hi": q.get("high"), "day_lo": q.get("low"),
             "mkt_pct": tse.get("pct"), "mkt_last": tse.get("last"), "mkt_open": tse_open,
             "grp_pct": sum(others) / len(others) if others else None,
             "up_lim": q.get("upper_limit"), "lo_lim": q.get("lower_limit"),
             # 沒有 5 分K 時,用上一輪到這一輪的價格高低代替「這一根」的高低(拉回均價線規則用)
             "bar_hi": max(band), "bar_lo": min(band)}
        r = bias.score(f)
        if active and code not in k5:
            bar_src["snap"] += 1
            hits, st["armed"] = bias.rule_hits(f, st.get("armed") or {})
            for rk in sorted(hits):
                if rk not in st["trig"]:
                    st["trig"][rk] = {"t": run_time.strftime("%H:%M"), "m": round(m, 1), "price": q["last"], "score": r["score"]}
        for rk, tg in (st.get("trig") or {}).items():
            rule = rules.get(rk) or {}
            side = bias.RULE_SIDE[rk]
            sg = 1 if side == "long" else -1
            age = round(m - tg["m"], 1)
            stop_pct, tgt_pct = rule.get("stop"), rule.get("target")
            items.append({"code": code, "name": q["name"], "rule": rk, "rule_name": rule.get("name") or rk, "side": side,
                          "holds": rule.get("holds", False), "trig_t": tg.get("close_t") or tg["t"], "trig_price": tg["price"],
                          "trig_score": tg["score"], "trig_src": tg.get("src", "snap"),
                          "age_min": age, "fresh": active and age <= BIAS_FRESH_MIN,
                          "score": r["score"], "parts": r["parts"], "reasons": bias.reasons(r["parts"], side),
                          "last": q["last"], "pct": q.get("pct"), "vwap": round(vw, 2) if vw else None,
                          "move_pct": round(sg * (q["last"] / tg["price"] - 1) * 100, 2),
                          "stop": round(tg["price"] * (1 - sg * stop_pct / 100), 2) if stop_pct else None,
                          "target": round(tg["price"] * (1 + sg * tgt_pct / 100), 2) if tgt_pct else None,
                          "stop_pct": stop_pct, "target_pct": tgt_pct})
    hist["bias_state"] = state
    if k5:
        hist["orb"], hist["orb_src"] = orb, "k5"
        hist.setdefault("orb_t", "09:15")
    if hist.get("date") == today:
        write_json_atomic(HISTORY_FILE, hist)
    items.sort(key=lambda x: (not x["fresh"], x["age_min"], -abs(x["score"])))   # 剛觸發在前,越新越前面
    last_bar = max((v[0][-1]["t"] for v in k5.values()), default=None)
    return {"as_of": run_time.strftime("%H:%M"), "active": active, "orb_t": hist.get("orb_t"), "fresh_min": BIAS_FRESH_MIN,
            "threshold": bias.THRESHOLD, "strong": bias.STRONG, "weights": bias.WEIGHTS, "rules": rules, "items": items,
            "n_holds": sum(1 for r in rules.values() if r["holds"]), "pace_src": pace_src,
            "bar_src": bar_src, "k5_last": last_bar}


def update_history(run_time, indices_out, watchlist_out, opening_state=None):
    """把這次抓到的價格疊加進 data/intraday_history.json。
    只留「今天」的點(用台北日期判斷,跨到隔天自動重置),最多留 MAX_POINTS_PER_DAY 筆,
    避免檔案越養越大。每筆存 last 價(夠畫走勢小圖),自選股另外存當下的累積成交量(wlv),
    讓網頁可以用「這次量-上次量」算出每個5分鐘區間自己的量,疊出近似K線圖的量能長條。"""
    today_str = run_time.strftime("%Y-%m-%d")

    history = {"date": today_str, "points": []}
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if existing.get("date") == today_str:
                history = existing
            else:
                try:
                    log_bias_day(existing)   # 換日了:前一天的盤中觸發紀錄先存起來(收盤後通常已經存過)
                except Exception as e:  # noqa: BLE001  存檔是加分功能
                    print(f"[警告] 觸發紀錄存檔失敗: {e}")
            if existing.get("date") != today_str and review is not None:
                # 換日了:舊的一天要被清掉之前,先確認它有存進 data/intraday_archive/(收盤後通常已經存過)
                try:
                    if not os.path.exists(os.path.join(review.ARCHIVE_DIR, f"{existing.get('date')}.json")):
                        review.archive_day(existing)
                except Exception as e:  # noqa: BLE001  存檔是加分功能
                    print(f"[警告] 盤中走勢存檔失敗: {e}")
        except (json.JSONDecodeError, OSError):
            pass

    point = {
        "t": run_time.isoformat(),
        "idx": {q["code"]: q["last"] for q in indices_out if q.get("last") is not None},
        "wl": {q["code"]: q["last"] for q in watchlist_out if q.get("last") is not None},
        "wlv": {q["code"]: q["volume"] for q in watchlist_out if q.get("volume") is not None},
    }
    wla = {q["code"]: q["amt"] for q in watchlist_out if _num_ok(q.get("amt"))}
    if wla:
        point["wla"] = wla   # 累積成交金額(億),資金流向優先用這個,比「量×價」準
    history["points"].append(point)
    history["points"] = history["points"][-MAX_POINTS_PER_DAY:]
    # 開盤區間(09:00-09:15 高低):09:15 後第一輪記下當時的今日高低,之後不再改;
    # 太晚才抓到(超過 BIAS_ORB_LATE 分鐘)就不記,避免把整個早盤當成開盤區間
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    if "orb" not in history and BIAS_ORB_MIN <= m < BIAS_ORB_LATE:
        history["orb"] = {q["code"]: [q["high"], q["low"]] for q in watchlist_out if _num_ok(q.get("high"), q.get("low"))}
        history["orb_t"] = run_time.strftime("%H:%M")
    if opening_state is not None:
        history["opening"] = opening_state

    write_json_atomic(HISTORY_FILE, history)


def _is_real_trading_day(bars):
    """bars是{code:{h,l,c,v}}這種「一天份」的資料。判斷依據:只要有任何一檔股票成交量
    是正的、或是最高不等於最低(代表當天價格真的有動),就當作是真的有開盤交易的一天。
    國定假日/颱風假這種排程照跑但其實沒開盤的日子,cnyes回傳的每一檔都會是量=0、
    高=低=昨收的死數字,全部檔位都符合這兩個條件才會判斷為「非交易日」。"""
    if not bars:
        return False
    for bar in bars.values():
        if bar.get("v"):
            return True
        if bar.get("h") is not None and bar.get("l") is not None and bar["h"] != bar["l"]:
            return True
    return False


def _dedupe_days(days):
    """days新到舊。若某一天跟「比它更舊的那一天」在90%以上的股票上高低收完全相同,
    代表那天其實沒開盤(cnyes假日會回傳前一天的完整數字),把這個假日移除。"""
    out = []
    for i, day in enumerate(days):
        bars = day.get("bars") or {}
        older = (days[i + 1].get("bars") or {}) if i + 1 < len(days) else {}
        common = [c for c in bars if c in older]
        if common:
            same = sum(1 for c in common if all(bars[c].get(k) == older[c].get(k) for k in ("h", "l", "c")))
            if same / len(common) >= 0.9:
                continue
        out.append(day)
    return out


def update_daily_bars(run_time, watchlist_out):
    """維護 data/daily_bars.json:存「今天目前為止」+「最近 MAX_HISTORY_DAYS 個交易日」的
    高低收量(近似值,收盤價用當天最後一次抓到的成交價,成交量同理)。換日期時自動把舊的
    「今天」疊進歷史清單最前面(新到舊排列)。

    只用這支程式本來就在抓的cnyes報價滾動累積,不必再多接證交所的歷史API、也不用分上市上櫃,
    壞處是剛上線前幾天資料還不夠多,CDP/量能倍率/多日趨勢都要等資料長出來才會生效,這是刻意
    的取捨,詳見檔案開頭的說明。

    回傳 (prev_bars, history_days):
      prev_bars: 前一個交易日的 {code:{h,l,c,v}},給 compute_cdp() 用。
      history_days: 新到舊排列、不含今天的歷史清單,給量能倍率、多日趨勢用。
    """
    today_str = run_time.strftime("%Y-%m-%d")
    stored = load_json_safe(DAILY_BARS_FILE, None)
    if stored is None and os.path.exists(DAILY_BARS_FILE):
        # 檔案存在但讀不出來(壞檔):不要退回v4舊檔把歷史洗成1天,直接中止這次,保留原檔讓人查
        raise RuntimeError("data/daily_bars.json 存在但無法解析,中止以保護歷史資料")

    if stored is None:
        stored = {"date": None, "today": {}, "days": []}

    stored["days"] = _dedupe_days(stored.get("days", []))

    if stored.get("date") != today_str:
        # 只有「看起來真的有開盤交易」的一天才滾進歷史;國定假日排程照跑但沒開盤的話,
        # 那天的死數字直接丟棄不留痕跡,換日期後從頭累積「今天」,不會汙染CDP/量能歷史。
        if stored.get("today") and _is_real_trading_day(stored["today"]):
            stored.setdefault("days", []).insert(0, {"date": stored.get("date"), "bars": stored["today"]})
            stored["days"] = stored["days"][:MAX_HISTORY_DAYS]
        stored["today"] = {}
        stored["date"] = today_str

    for q in watchlist_out:
        if q.get("high") is not None and q.get("low") is not None and q.get("last") is not None:
            stored["today"][q["code"]] = {
                "h": q["high"], "l": q["low"], "c": q["last"], "v": q.get("volume"),
            }

    write_json_atomic(DAILY_BARS_FILE, stored)

    days = stored.get("days", [])
    prev_bars = days[0]["bars"] if days else {}
    return prev_bars, days


def compute_volume_multiple(today_volume, code, history_days):
    """量能倍率 = 今日成交量 / 最近 VOLUME_LOOKBACK_DAYS 個交易日的平均成交量。
    不到3天歷史資料時回傳 None,網頁端要顯示「資料還在累積中」,不要硬算出一個不可靠的倍率。"""
    if today_volume is None:
        return None
    vols = []
    for day in history_days[:VOLUME_LOOKBACK_DAYS]:
        bar = (day.get("bars") or {}).get(code)
        if bar and bar.get("v"):
            vols.append(bar["v"])
    if len(vols) < 3:
        return None
    avg = sum(vols) / len(vols)
    return round(today_volume / avg, 2) if avg else None


def compute_cdp_trend(code, history_days, today_cdp):
    """回推最近幾天「當時」適用的CDP近高/近低值,串成一條由舊到新的小時間序列,
    讓網頁可以畫出壓力/支撐是不是越墊越高/越墊越低。history_days 新到舊排列、不含今天;
    每一天要搭配「它的前一天」才能算出當天的CDP,所以最多隻能往回推 len(history_days)-1 天。"""
    points = []
    for i in range(len(history_days) - 1, 0, -1):
        c = compute_cdp((history_days[i].get("bars") or {}).get(code))
        if c:
            points.append({"date": history_days[i - 1].get("date"), "nh": c["nh"], "nl": c["nl"], "cdp": c["cdp"]})
    if today_cdp:
        points.append({"date": "今天", "nh": today_cdp["nh"], "nl": today_cdp["nl"], "cdp": today_cdp["cdp"]})
    return points[-CDP_TREND_POINTS:]


def compute_cdp(prev_hlc_for_code):
    """CDP逆勢操作系統:用前一個交易日的高/低/收算今天的樞紐價跟近高/近低值。
    prev_hlc_for_code 是 {"h":前高, "l":前低, "c":前收} 或 None/缺值時回傳 None(表示還沒有
    足夠資料可以算,網頁端要自己 fallback 回今日高/今日低)。"""
    if not prev_hlc_for_code:
        return None
    h, l, c = prev_hlc_for_code.get("h"), prev_hlc_for_code.get("l"), prev_hlc_for_code.get("c")
    if h is None or l is None or c is None:
        return None
    cdp = (h + l + 2 * c) / 4
    rng = h - l
    return {
        "cdp": round(cdp, 4),
        "nh": round(2 * cdp - l, 4),   # 近高值,當壓力參考
        "nl": round(2 * cdp - h, 4),   # 近低值,當支撐參考
        "ah": round(cdp + rng, 4),     # 最高值
        "al": round(cdp - rng, 4),     # 最低值
        "basis": {"h": h, "l": l, "c": c},
    }


def _valid_bar(h, l, c):
    try:
        return h > 0 and l > 0 and c > 0 and h >= l and l - 1e-6 <= c <= h + 1e-6
    except TypeError:
        return False


_HIST_ALIASES = {"t": ("t", "time", "timestamp", "date"), "o": ("o", "open"), "h": ("h", "high"),
                 "l": ("l", "low"), "c": ("c", "close"), "v": ("v", "volume", "vol")}
_HIST_STATE = {"variant": 0, "win": 0, "debug": None, "fails": {}}   # variant:上次成功的參數寫法;debug:第一筆失敗回應的樣本(診斷用)


class _EmptyHistory(ValueError):
    """API 正常回應,但這檔股票沒有任何日K(不是格式問題,重試也沒用)。"""


def _to_date(ts):
    if isinstance(ts, str):
        return ts[:10]
    ts = float(ts)
    if ts > 1e11:   # 毫秒
        ts /= 1000.0
    return datetime.fromtimestamp(ts, TAIPEI).strftime("%Y-%m-%d")


def _parse_history(payload):
    """把各種可能的日K回傳格式整理成 {t,o,h,l,c,v} 欄位陣列。
    支援:data 是欄位陣列的字典(t/o/h/l/c/v 或 open/high/low/close/volume)、
    data 是一列一根K的字典清單、data 是 [時間,開,高,低,收,量] 的陣列清單。看不懂就丟 ValueError。"""
    data = payload.get("data") if isinstance(payload, dict) else payload
    cols = {}
    if isinstance(data, dict):
        for k, names in _HIST_ALIASES.items():
            for nm in names:
                if isinstance(data.get(nm), list):
                    cols[k] = data[nm]
                    break
    elif isinstance(data, list) and data and isinstance(data[0], dict):
        cols = {k: [] for k in _HIST_ALIASES}
        for row in data:
            for k, names in _HIST_ALIASES.items():
                cols[k].append(next((row[n] for n in names if n in row), None))
    elif isinstance(data, list) and data and isinstance(data[0], (list, tuple)) and len(data[0]) >= 5:
        cols = {k: [r[i] if i < len(r) else None for r in data] for i, k in enumerate("tohlcv")}
    t, h, l, c = (cols.get(k) or [] for k in "thlc")
    if cols and "t" in cols and not t and not h and not l and not c:
        raise _EmptyHistory("日K無資料")
    if not t or not (len(t) == len(h) == len(l) == len(c)):
        raise ValueError("日K格式不符")
    return cols


def fetch_history_one(code, run_time):
    """抓單一股票最近約100個日曆天的日K。回傳由舊到新排列的 [{d,o,h,l,c,v}],只留通過基本檢查的。
    參數 from/to 的先後順序不確定(有些平台是 from 比 to 大),兩種都試,記住成功的那種。
    格式不符就丟例外,並把第一筆失敗回應的前300字存起來(寫進 daily_official.json 的 debug),方便診斷。"""
    to_ts = int(run_time.timestamp())
    windows = [HISTORY_FETCH_DAYS_LONG, HISTORY_FETCH_DAYS]
    wins = [_HIST_STATE["win"]] + [i for i in range(len(windows)) if i != _HIST_STATE["win"]]
    vars_ = [_HIST_STATE["variant"]] + [i for i in range(2) if i != _HIST_STATE["variant"]]
    cols = None
    attempts = empties = 0
    for wi in wins:
        old_ts = to_ts - windows[wi] * 86400
        variants = [(old_ts, to_ts), (to_ts, old_ts)]
        for vi in vars_:
            frm, to = variants[vi]
            params = {"resolution": "D", "symbol": f"TWS:{code}:STOCK", "from": frm, "to": to}
            resp = requests.get(CNYES_HISTORY_URL, params=params, headers=HEADERS, timeout=HISTORY_TIMEOUT)
            resp.raise_for_status()
            attempts += 1
            try:
                cols = _parse_history(resp.json())
                _HIST_STATE["variant"], _HIST_STATE["win"] = vi, wi
                break
            except _EmptyHistory:
                empties += 1
            except (ValueError, TypeError, AttributeError):
                pass
            txt = getattr(resp, "text", "")
            sample = f"{code} win{windows[wi]} variant{vi} HTTP{getattr(resp, 'status_code', '?')} {str(txt)[:300]}"
            _HIST_STATE["last_sample"] = sample
            if _HIST_STATE["debug"] is None:
                _HIST_STATE["debug"] = sample
        if cols is not None:
            break
    if cols is None:
        if attempts and empties == attempts:
            raise _EmptyHistory("日K無資料")
        if len(_HIST_STATE["fails"]) < 12:
            _HIST_STATE["fails"][code] = _HIST_STATE.get("last_sample", "")
        raise ValueError("日K格式不符")
    t, o, h, l, c, v = (cols.get(k) or [] for k in "tohlcv")
    bars = []
    for i in range(len(t)):
        try:
            if not _valid_bar(h[i], l[i], c[i]):
                continue
            bars.append({
                "d": _to_date(t[i]),
                "o": o[i] if i < len(o) else None,
                "h": h[i], "l": l[i], "c": c[i],
                "v": v[i] if i < len(v) else None,
            })
        except (TypeError, ValueError):
            continue
    bars.sort(key=lambda b: b["d"])
    return bars[-OFFICIAL_KEEP_DAYS:]


def refresh_official_bars(run_time):
    """正式日K逐檔追蹤:每檔記錄「哪一天抓成功」,今天還沒成功的檔,同一天之內再補抓。
    每一輪最多花 REFRESH_BUDGET_SECONDS 秒,超過就留給下一輪;有失敗的話一小時內不重打。
    任何例外都不往外拋,日K是加分資料,抓不到不能影響即時報價主流程。"""
    today = run_time.strftime("%Y-%m-%d")
    stored = load_json_safe(DAILY_OFFICIAL_FILE, {}) or {}
    fetched = dict(stored.get("fetched") or {})
    no_data = set(stored.get("no_data") or [])
    schema_ok = stored.get("keep_days") == OFFICIAL_KEEP_DAYS
    if not schema_ok:   # 保留天數改版:今天全部重抓一次,把歷史補長
        fetched, no_data = {}, set()
    # 收盤後(13:32起)再把今天的日K整批重抓一次:盤中抓到的今天那根是「抓當下」的半成品,
    # 收盤後才是正式的高低收量。每檔收盤後抓成功就記進 finalized。
    after_close = run_time.hour * 60 + run_time.minute >= 13 * 60 + 32
    finalized = dict(stored.get("finalized") or {}) if schema_ok else {}
    needed = [c for c in WATCHLIST_NAMES if fetched.get(c) != today or (after_close and finalized.get(c) != today)]
    if not needed:
        return stored
    last_try = stored.get("last_attempt")
    if schema_ok and stored.get("last_attempt_date") == today and last_try:
        try:
            gap = HISTORY_RETRY_GAP_FAIL
            if (run_time - datetime.fromisoformat(last_try)).total_seconds() < gap:
                return stored
        except ValueError:
            pass

    merged = {c: v for c, v in (stored.get("bars") or {}).items() if c in WATCHLIST_NAMES}   # 不在自選股的舊代號順手清掉
    errors = []
    started = time.time()
    for code in needed:
        if time.time() - started > REFRESH_BUDGET_SECONDS:
            errors.append("本輪時間用完,其餘留給下一輪")
            break
        try:
            bars = fetch_history_one(code, run_time)
            if bars:
                merged[code] = bars
                fetched[code] = today
                if after_close:
                    finalized[code] = today
                no_data.discard(code)
            else:
                errors.append(f"{code}: 沒有可用資料")
        except _EmptyHistory:
            fetched[code] = today     # 來源明確回覆沒有這檔的日K,今天不再重試
            if after_close:
                finalized[code] = today
            no_data.add(code)
        except Exception as e:  # noqa: BLE001  日K失敗不能中斷主流程
            errors.append(f"{code}: {type(e).__name__} {str(e)[:60]}")
        time.sleep(0.15)

    total = len(WATCHLIST_NAMES)
    ok = sum(1 for c in WATCHLIST_NAMES if fetched.get(c) == today)
    nd = sorted(c for c in no_data if c in WATCHLIST_NAMES)
    status = f"{'ok' if ok == total else ('partial' if ok else 'fail')} {ok}/{total}"
    if nd:
        status += "(來源無日K:" + ",".join(nd) + ")"
    result = {
        "fetched": fetched,
        "finalized": finalized,
        "last_attempt": run_time.isoformat(),
        "last_attempt_date": today,
        "status": status,
        "keep_days": OFFICIAL_KEEP_DAYS,
        "no_data": nd,
        "source": "cnyes 日K歷史API (resolution=D)",
        "errors": errors[:10],
        "debug": _HIST_STATE["debug"],
        "fail_samples": _HIST_STATE["fails"],
        "bars": merged,
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        write_json_atomic(DAILY_OFFICIAL_FILE, result)
    except (OSError, ValueError):
        pass
    return result


def compute_swing(bars):
    """bars: 由舊到新、不含今天的日K清單(每筆至少有 h、l,c可有可無)。
    回傳最近5/10/20日的最高/最低(實際用了幾天也一併回傳)、5日平均振幅(adr5,百分比)、
    以及5/10/20/60日均線(收盤價平均,天數不夠就不給)。少於3天資料回傳 None。"""
    if not bars or len(bars) < 3:
        return None
    out = {}
    for n in (5, 10, 20):
        seg = bars[-n:]
        out[f"h{n}"] = max(b["h"] for b in seg)
        out[f"l{n}"] = min(b["l"] for b in seg)
        out[f"d{n}"] = len(seg)
    ranges = [(b["h"] - b["l"]) / b["c"] * 100 for b in bars[-5:] if b.get("c")]
    out["adr5"] = round(sum(ranges) / len(ranges), 2) if ranges else None
    closes = [b["c"] for b in bars if b.get("c")]
    ma = {}
    for n in (5, 10, 20, 60):
        if len(closes) >= n:
            ma[f"ma{n}"] = round(sum(closes[-n:]) / n, 2)
    out["ma"] = ma
    return out


TOUCH_TOL_ADR = 0.06     # 「碰到」的距離 = 該檔近10日平均振幅的 6%(限制在 0.05%~0.5%)
TOUCH_REV_ADR = 0.25     # 「明確彈開/回落」= 收盤離線至少平均振幅的 25%(限制在 0.2%~2%)
CONF_ADR = 0.2           # 線疊加的距離 = 平均振幅的 20%(限制在 0.3%~1%)
TOUCH_BASES = ("cdp", "sw5", "sw10", "sw20", "c1", "c2")   # c2=多條不同類的線疊在一起(疊加強度>=2),c1=單一線
VP_DAYS = 60             # 量能密集區用最近幾個交易日
VP_BIN_PCT = 0.5         # 量能分格寬度(佔現價 %)
VP_NODE_MULT = 1.5       # 某一格成交量 >= 平均 1.5 倍才算密集區
VOL_HI_MULT = 1.2        # 碰線當天量 >= 前5日均量 1.2 倍算放量
REGIME_WEAK = -1.0       # 自選股當日漲跌幅中位數 <= -1% 算大盤偏弱
REGIME_STRONG = 1.0
LINE_FAMILY = {"CDP": "cdp", "5日": "swing", "10日": "swing", "20日": "swing",
               "週線": "ma", "10日線": "ma", "月線": "ma", "季線": "ma", "量能區": "vp"}


def _num_ok(*xs):
    return all(isinstance(x, (int, float)) and not isinstance(x, bool) and x == x for x in xs)


def avg_range_pct(hist, n=10):
    """最近 n 根日K的平均振幅 (高-低)/收 %,資料不足回傳預設 2.0。用來讓各項門檻跟著每檔股票自己的波動走。"""
    rs = [(x["h"] - x["l"]) / x["c"] * 100 for x in (hist or [])[-n:] if _num_ok(x.get("h"), x.get("l"), x.get("c")) and x["c"] > 0]
    return sum(rs) / len(rs) if len(rs) >= 3 else 2.0


def touch_params(adr):
    tol = min(max(TOUCH_TOL_ADR * adr, 0.05), 0.5)
    rev = min(max(TOUCH_REV_ADR * adr, 0.2), 2.0)
    conf = min(max(CONF_ADR * adr, 0.3), 1.0)
    return tol, rev, conf


def regime_label(median_pct):
    if median_pct is None:
        return None
    return "weak" if median_pct <= REGIME_WEAK else "strong" if median_pct >= REGIME_STRONG else "normal"


def compute_regime_map(official_bars):
    """每個交易日「自選股漲跌幅中位數」。用自選股自己的日K推出來,不必另外抓大盤日K。
    至少20檔都有資料的日子才算,回傳 {日期: 中位數%}。"""
    by = {}
    for bars in (official_bars or {}).values():
        prev = None
        for b in bars or []:
            if not _num_ok(b.get("c")) or b["c"] <= 0:
                prev = None
                continue
            if prev:
                by.setdefault(b["d"], []).append((b["c"] / prev - 1) * 100)
            prev = b["c"]
    out = {}
    for d, v in by.items():
        if len(v) >= 20:
            v.sort()
            m = len(v) // 2
            out[d] = v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2
    return out


def compute_volume_nodes(bars, ref_price):
    """成交量密集區:把最近 VP_DAYS 天每天的成交量平均攤到當天的高低價區間,
    累加後找出比平均高 VP_NODE_MULT 倍的局部高點。回傳 (現價上方最近的密集價, 現價下方最近的密集價)。
    沒有成交量或資料太少回傳 (None, None)。"""
    if not _num_ok(ref_price) or ref_price <= 0:
        return None, None
    seg = [b for b in (bars or [])[-VP_DAYS:] if _num_ok(b.get("h"), b.get("l"), b.get("v")) and b["v"] > 0 and b["h"] >= b["l"]]
    if len(seg) < 10:
        return None, None
    lo, hi = min(b["l"] for b in seg), max(b["h"] for b in seg)
    w = ref_price * VP_BIN_PCT / 100
    nb = int((hi - lo) / w) + 1
    if nb > 400:
        nb = 400
        w = (hi - lo) / nb
    vol = [0.0] * nb
    for b in seg:
        i0 = min(int((b["l"] - lo) / w), nb - 1)
        i1 = min(int((b["h"] - lo) / w), nb - 1)
        share = b["v"] / (i1 - i0 + 1)
        for i in range(i0, i1 + 1):
            vol[i] += share
    nz = [x for x in vol if x > 0]
    if not nz:
        return None, None
    mean = sum(nz) / len(nz)
    nodes = []
    for i in range(nb):
        left = vol[i - 1] if i > 0 else 0
        right = vol[i + 1] if i < nb - 1 else 0
        if vol[i] >= mean * VP_NODE_MULT and vol[i] > left and vol[i] >= right:
            nodes.append(lo + (i + 0.5) * w)
    up = [x for x in nodes if x > ref_price * 1.0005]
    dn = [x for x in nodes if x < ref_price * 0.9995]
    return (min(up) if up else None), (max(dn) if dn else None)


def low_range_pct(code):
    return ETF_LOW_RELIABILITY_RANGE_PCT if str(code).startswith("00") else LOW_RELIABILITY_RANGE_PCT


def level_candidates(hist, ref_price, low_pct=None):
    """用 hist(由舊到新、不含評估當天)列出所有候選線:[(價位, 名稱)]。
    CDP 近高/近低(前一天振幅太小就不算)、5/10/20日高低、5/10/20/60日均線、量能密集區。"""
    out = []
    if not hist:
        return out
    last = hist[-1]
    if _num_ok(last.get("h"), last.get("l"), last.get("c")) and last["c"] > 0:
        if (last["h"] - last["l"]) / last["c"] * 100 >= (LOW_RELIABILITY_RANGE_PCT if low_pct is None else low_pct):
            cd = compute_cdp(last)
            if cd:
                out += [(cd["nh"], "CDP"), (cd["nl"], "CDP")]
    for n in (5, 10, 20):
        seg = [x for x in hist[-n:] if _num_ok(x.get("h"), x.get("l"))]
        if len(seg) == n:
            out += [(max(x["h"] for x in seg), f"{n}日"), (min(x["l"] for x in seg), f"{n}日")]
    closes = [x["c"] for x in hist if _num_ok(x.get("c"))]
    for n, nm in ((5, "週線"), (10, "10日線"), (20, "月線"), (60, "季線")):
        if len(closes) >= n:
            out.append((sum(closes[-n:]) / n, nm))
    up, dn = compute_volume_nodes(hist, ref_price)
    for v in (up, dn):
        if v:
            out.append((v, "量能區"))
    return [(p, s) for p, s in out if _num_ok(p) and p > 0]


def cluster_levels(cands, tol_pct=0.5):
    """把相差 tol_pct(%)以內的線併成一區。strength=區內「不同類別」的線有幾類
    (CDP、波段高低、均線、量能區各算一類;5日高和10日高同價不會被算成兩條)。"""
    groups = []
    for p, s in sorted(cands):
        if groups and p - groups[-1]["start"] <= groups[-1]["start"] * tol_pct / 100:
            groups[-1]["items"].append((p, s))
        else:
            groups.append({"start": p, "items": [(p, s)]})
    out = []
    for g in groups:
        names = []
        for _, s in g["items"]:
            if s not in names:
                names.append(s)
        fam = {LINE_FAMILY.get(s, s) for s in names}
        out.append({"price": round(sum(p for p, _ in g["items"]) / len(g["items"]), 4),
                    "n": len(fam), "srcs": names})
    return out


def split_clusters(cands, ref_price, tol_pct=0.5):
    res = cluster_levels([(p, s) for p, s in cands if p > ref_price], tol_pct)
    sup = cluster_levels([(p, s) for p, s in cands if p < ref_price], tol_pct)
    return res, sup


def _empty_ns():
    return {"n": 0, "held": 0, "rev": 0}


def new_touch_stats():
    st = {k: {"res": _empty_ns(), "sup": _empty_ns()} for k in TOUCH_BASES}
    st["vol"] = {side: {"hi": {"n": 0, "rev": 0}, "lo": {"n": 0, "rev": 0}} for side in ("res", "sup")}
    st["reg"] = {r: {side: {"n": 0, "rev": 0} for side in ("res", "sup")} for r in ("weak", "normal", "strong")}
    st["base"] = {"res": _empty_ns(), "sup": _empty_ns()}   # 對照組:隨機價位的碰線結果
    st["fol"] = {side: {"n1": 0, "ok1": 0, "n3": 0, "ok3": 0} for side in ("res", "sup")}
    st["days"] = 0
    return st


def add_stats(dst, src):
    """把一檔股票的回測結果加進總計(巢狀字典裡的數字逐項相加)。"""
    for k, v in src.items():
        if isinstance(v, dict):
            add_stats(dst[k], v)
        elif k == "days":
            dst[k] = max(dst[k], v)
        else:
            dst[k] += v


def compute_touch_stats(series, regime=None, low_pct=None):
    """觸及回測:用正式日K(由舊到新、不含今天)逐日檢驗「前一天收盤時就能算出來的線」。
    每一天只用當時看得到的資料算 CDP 近高/近低、5/10/20日高低(不含當天),再看當天:
      壓力:最高價進到線的 tol 內算碰到;收盤沒站上算 held;收盤低於線 rev 以上算 rev。
      支撐:最低價進到線內算碰到;收盤沒跌破算 held;收盤高於線 rev 以上算 rev。
      tol / rev / 疊加距離都依「該檔近10日平均振幅」換算(touch_params),高低波動的股票才有可比性。
    另外把所有候選線(含均線、量能密集區)併成「疊加區」:c2=不同類的線疊在一起,c1=單一線。
    並把每次碰線依「當天是否放量」「大盤強弱」分開統計(只記 n 與 rev)。
    開盤就跳空越過線的日子不算;CDP 前一天若振幅太小(漲跌停鎖死)也不算。
    回傳 None 表示可回測的天數少於5天。"""
    bars = [b for b in (series or []) if _num_ok(b.get("h"), b.get("l"), b.get("c"))]
    if len(bars) < 6:
        return None
    st = new_touch_stats()
    rnd = random.Random(20261019)
    tol = rev = 0.0015

    def test(side, line, b, o):
        """回傳 (有碰到, 收盤守住, 明確彈開/回落);跳空越過回傳 None"""
        if side == "res":
            if o is not None and o >= line:
                return None
            if b["h"] < line * (1 - tol):
                return (False, False, False)
            return (True, b["c"] < line, b["c"] <= line * (1 - rev))
        if o is not None and o <= line:
            return None
        if b["l"] > line * (1 + tol):
            return (False, False, False)
        return (True, b["c"] > line, b["c"] >= line * (1 + rev))

    for i in range(1, len(bars)):
        b, pb = bars[i], bars[i - 1]
        o = b.get("o") if _num_ok(b.get("o")) else None
        tol_p, rev_p, conf_p = touch_params(avg_range_pct(bars[:i]))
        tol, rev = tol_p / 100, rev_p / 100
        lv = {}
        pr = (pb["h"] - pb["l"]) / pb["c"] * 100 if pb["c"] else 0
        if pr >= (LOW_RELIABILITY_RANGE_PCT if low_pct is None else low_pct):
            cd = compute_cdp(pb)
            if cd:
                lv["cdp"] = (cd["nh"], cd["nl"])
        for n in (5, 10, 20):
            seg = bars[max(0, i - n):i]
            if len(seg) == n:
                lv[f"sw{n}"] = (max(x["h"] for x in seg), min(x["l"] for x in seg))
        # 對照組:離昨收 0.3~1.5 倍平均振幅的隨機價位(固定種子,每次算出來一樣),用同樣的規則統計
        adr_ = avg_range_pct(bars[:i]) / 100
        if adr_ > 0 and pb["c"] > 0:
            for _ in range(2):
                dist = rnd.uniform(0.3, 1.5) * adr_
                for side, line in (("res", pb["c"] * (1 + dist)), ("sup", pb["c"] * (1 - dist))):
                    r_ = test(side, line, b, o)
                    if r_ and r_[0]:
                        x_ = st["base"][side]
                        x_["n"] += 1
                        x_["held"] += 1 if r_[1] else 0
                        x_["rev"] += 1 if r_[2] else 0
        for k, (R, S) in lv.items():
            for side, line in (("res", R), ("sup", S)):
                if line > 0:
                    r = test(side, line, b, o)
                    if r and r[0]:
                        x = st[k][side]
                        x["n"] += 1
                        x["held"] += 1 if r[1] else 0
                        x["rev"] += 1 if r[2] else 0
        # 疊加區 + 放量 + 大盤強弱
        hist = bars[:i]
        ref = pb["c"]
        vols = [x["v"] for x in bars[max(0, i - 5):i] if _num_ok(x.get("v")) and x["v"] > 0]
        vol_hi = None
        if len(vols) >= 3 and _num_ok(b.get("v")) and b["v"] > 0:
            vol_hi = b["v"] >= VOL_HI_MULT * (sum(vols) / len(vols))
        rg = regime_label(regime.get(b.get("d"))) if regime else None
        res_cl, sup_cl = split_clusters(level_candidates(hist, ref, low_pct), ref, conf_p)
        for side, cls in (("res", res_cl), ("sup", sup_cl)):
            for cl in cls:
                r = test(side, cl["price"], b, o)
                if not (r and r[0]):
                    continue
                k = "c2" if cl["n"] >= 2 else "c1"
                x = st[k][side]
                x["n"] += 1
                x["held"] += 1 if r[1] else 0
                x["rev"] += 1 if r[2] else 0
                if r[1]:  # 碰線當天守住,看隔天、第3天收盤是否還在線的同一側
                    fy = st["fol"][side]
                    ln = cl["price"]
                    for gap, nk, ok_k in ((1, "n1", "ok1"), (3, "n3", "ok3")):
                        if i + gap < len(bars) and _num_ok(bars[i + gap].get("c")):
                            fy[nk] += 1
                            cc = bars[i + gap]["c"]
                            fy[ok_k] += 1 if ((cc < ln) if side == "res" else (cc > ln)) else 0
                if vol_hi is not None:
                    y = st["vol"][side]["hi" if vol_hi else "lo"]
                    y["n"] += 1
                    y["rev"] += 1 if r[2] else 0
                if rg:
                    y = st["reg"][rg][side]
                    y["n"] += 1
                    y["rev"] += 1 if r[2] else 0
    st["days"] = len(bars) - 1
    return st


TOUCH_MEMO = {}   # {代號: (輸入, 結果)};loop.py 每輪重載本模組後會換成它留著的那一份


def touch_stats(code, *args):
    """compute_touch_stats 的輸入一整天幾乎不變,每輪重算 79 檔要好幾秒;輸入完全一樣就沿用上一輪的結果。"""
    hit = TOUCH_MEMO.get(code)
    if hit is None or hit[0] != args:
        hit = TOUCH_MEMO[code] = (deepcopy(args), compute_touch_stats(*args))
    return deepcopy(hit[1])


def _close_matches(c, ref):
    return abs(c - ref) <= max(0.05, ref * OFFICIAL_MISMATCH_PCT / 100)


def compute_cdp_trend_official(bars, today_cdp):
    """用正式日K(由舊到新、不含今天)回推最近幾天「當時」的CDP近高/近低,最後接上今天的CDP。"""
    pts = []
    for i in range(1, len(bars)):
        c = compute_cdp(bars[i - 1])
        if c:
            pts.append({"date": bars[i]["d"], "nh": c["nh"], "nl": c["nl"], "cdp": c["cdp"]})
    if today_cdp:
        pts.append({"date": "今天", "nh": today_cdp["nh"], "nl": today_cdp["nl"], "cdp": today_cdp["cdp"]})
    return pts[-CDP_TREND_POINTS:]


def build_levels(watchlist_out, prev_bars, history_days, official, today):
    """為每檔股票填入 cdp(含資料來源/日期/可靠度與原因)、swing、cdp_trend、volume_multiple。
    前一日高低收優先用正式日K,但必須通過驗證:最後一根距今不超過7天、收盤價跟今天報價的昨收
    幾乎一致(0.3%或0.05元)。驗證不過就退回 daily_bars 的記錄,並在備用記錄的收盤也對不上
    昨收時把CDP標成不可靠(basis_mismatch)。"""
    official_bars = (official or {}).get("bars") or {}
    summary = new_touch_stats()
    summary["stocks"] = 0
    regime_map = compute_regime_map(official_bars)
    pcts = sorted(q["pct"] for q in watchlist_out if _num_ok(q.get("pct")))
    med_today = None
    if len(pcts) >= 20:
        m = len(pcts) // 2
        med_today = pcts[m] if len(pcts) % 2 else (pcts[m - 1] + pcts[m]) / 2
    summary["regime_today"] = {"median_pct": round(med_today, 2), "label": regime_label(med_today)} if med_today is not None else None
    today_date = datetime.strptime(today, "%Y-%m-%d").date()
    corp_events = corp.load_events()
    for q in watchlist_out:
        code = q["code"]
        pc = q.get("prev_close")
        # 正式日K先還原權值(過去的除息/配股/減資),高低點、均線、量能區、觸及回測才不會被除權息跳空扭曲
        ob = [dict(b) for b in (official_bars.get(code) or []) if b.get("d") and b["d"] < today]
        adj_n = len(corp.adjust_bars(ob, corp_events.get(code)))
        ex_today = None
        prev = prev_bars.get(code)
        src, basis_date, use_official = "sampled", None, False
        if ob:
            lastb = ob[-1]
            try:
                age = (today_date - datetime.strptime(lastb["d"], "%Y-%m-%d").date()).days
            except ValueError:
                age = 999
            ok_date = age <= OFFICIAL_MAX_AGE_DAYS
            # 不能比我們自己記錄到的「最近一個交易日」更舊,否則代表日K API還沒更新到昨天
            expected = (history_days[0].get("date") if history_days else None)
            if ok_date and expected and lastb["d"] < expected:
                ok_date = False
            ok_close = (pc is None) or _close_matches(lastb["c"], pc)
            if ok_date and not ok_close and _num_ok(pc) and pc > 0:
                # 日期對、收盤卻和報價昨收對不上:今天除權息/減資,報價昨收已經是參考價,整段依參考價調整
                ex_today = corp.adjust_to_reference(ob, pc)
                ok_close = ex_today is not None and _close_matches(ob[-1]["c"], pc)
            if ok_date and ok_close:
                prev = {"h": lastb["h"], "l": lastb["l"], "c": lastb["c"]}
                src, basis_date, use_official = "official", lastb["d"], True
            else:
                q["official_mismatch"] = True

        # 取得「由舊到新」的日線序列,給波段高低/均線/漲跌停判斷用
        if use_official:
            series = ob
        else:
            series = []
            for day in reversed(history_days):
                b = (day.get("bars") or {}).get(code)
                if b and b.get("h") is not None and b.get("l") is not None:
                    series.append({"d": day.get("date"), "h": b["h"], "l": b["l"], "c": b.get("c")})

        cdp = compute_cdp(prev)
        if cdp:
            h, l, c = cdp["basis"]["h"], cdp["basis"]["l"], cdp["basis"]["c"]
            rng_pct = round((h - l) / c * 100, 2) if c else None
            cdp["basis"]["source"] = src
            if basis_date:
                cdp["basis"]["date"] = basis_date
            if src == "official" and (adj_n or ex_today):
                cdp["basis"]["adjusted"] = {"past_events": adj_n, "ex_today": round(ex_today, 4) if ex_today else None}
            cdp["prev_range_pct"] = rng_pct

            prev_move = None
            if len(series) >= 2 and series[-1].get("c") and series[-2].get("c"):
                prev_move = (series[-1]["c"] - series[-2]["c"]) / series[-2]["c"] * 100
            reason = None
            if rng_pct is not None and rng_pct < low_range_pct(code):
                reason = "limit_lock" if (prev_move is not None and abs(prev_move) >= LIMIT_MOVE_PCT) else "narrow_range"
            elif src == "sampled" and pc and not _close_matches(c, pc):
                reason = "basis_mismatch"
            cdp["reliability"] = "low" if reason else "ok"
            if reason:
                cdp["low_reason"] = reason
            if prev_move is not None:
                cdp["prev_move_pct"] = round(prev_move, 2)
        q["cdp"] = cdp

        sw = compute_swing(series)
        if sw:
            sw["source"] = "official" if use_official else "sampled"
            sw["adjusted"] = bool(use_official and (adj_n or ex_today))
        q["swing"] = sw

        # 觸及回測:只用正式日K(取樣記錄太短、也沒有開盤價,不拿來回測)
        q["touch"] = None
        if use_official:
            try:
                ts_ = touch_stats(code, series, regime_map, low_range_pct(code))
            except Exception as e:  # noqa: BLE001  回測是加分資料,不能影響報價
                print(f"[警告] {code} 觸及回測失敗: {e}")
                ts_ = None
            q["touch"] = ts_
            if ts_:
                summary["stocks"] += 1
                add_stats(summary, ts_)

        # 疊加區與量能密集區:用「現價」把候選線分成上方壓力、下方支撐,各留最近2區
        q["conf"] = None
        q["vp"] = None
        try:
            ref = q.get("last") if _num_ok(q.get("last")) and q["last"] > 0 else None
            if ref and series:
                res_cl, sup_cl = split_clusters(level_candidates(series, ref, low_range_pct(code)), ref, touch_params(avg_range_pct(series))[2])
                res_cl = sorted(res_cl, key=lambda c: c["price"])[:2]
                sup_cl = sorted(sup_cl, key=lambda c: -c["price"])[:2]
                q["conf"] = {"res": res_cl, "sup": sup_cl}
                up, dn = compute_volume_nodes(series, ref)
                q["vp"] = {"res": round(up, 4) if up else None, "sup": round(dn, 4) if dn else None}
        except Exception as e:  # noqa: BLE001
            print(f"[警告] {code} 疊加區計算失敗: {e}")

        q["ex_today"] = round(ex_today, 4) if ex_today else None   # 今天除權息/減資(參考價 ÷ 前一日收盤),網頁會提示
        q["volume_multiple"] = compute_volume_multiple(q.get("volume"), code, history_days)
        if use_official:
            q["cdp_trend"] = compute_cdp_trend_official(ob, cdp)
        else:
            q["cdp_trend"] = compute_cdp_trend(code, history_days, cdp)
    return summary


def load_json_safe(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def end_of_day_extras(run_time, indices_out, watchlist_out, regime_today):
    """13:31 之後每一輪:存今天的盤中走勢、重算收盤復盤、跑策略驗證。各自獨立,任何一個失敗都不影響其他。
    收盤後通常會跑兩輪(約13:31、13:36),第二輪資料最齊,結果會覆蓋第一輪。"""
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    if m < 271:
        return
    hist = load_json_safe(HISTORY_FILE, {}) or {}
    if review is not None:
        try:
            if hist.get("date") == run_time.strftime("%Y-%m-%d"):
                review.archive_day(hist)
        except Exception as e:  # noqa: BLE001
            print(f"[警告] 盤中走勢存檔失敗: {e}")
        try:
            review.build_review(run_time, watchlist_out, indices_out, regime_today, GROUP_OF, SIGNAL_STRATS, hist)
        except Exception as e:  # noqa: BLE001
            print(f"[警告] 收盤復盤失敗: {e}")
    if lab is not None:
        try:
            lab.run_all(SIGNAL_STRATS, GROUP_OF)
        except Exception as e:  # noqa: BLE001
            print(f"[警告] 策略驗證失敗: {e}")


def load_trade_flags(run_time):
    """當沖資格與處置/注意股:每個交易日第一輪向證交所/櫃買抓一次(tradeflags.py),之後讀 data/trade_flags.json。
    抓失敗不影響報價,沿用舊檔並在網頁標示資料日期。"""
    today = run_time.strftime("%Y-%m-%d")
    cur = load_json_safe(TRADE_FLAGS_FILE, {}) or {}
    if cur.get("date") == today and not any(v == "fail" for v in (cur.get("status") or {}).values()):
        return cur
    if cur.get("date") == today and cur.get("retry_at") and run_time.isoformat() < cur["retry_at"]:
        return cur
    try:
        import tradeflags
        new = tradeflags.fetch_flags(list(WATCHLIST_NAMES), today)
        if any(v == "fail" for v in new["status"].values()):
            new["retry_at"] = (run_time + timedelta(minutes=30)).isoformat()   # 有來源失敗,30 分鐘後再試
        write_json_atomic(TRADE_FLAGS_FILE, new, indent=1)
        return new
    except Exception as e:  # noqa: BLE001  交易限制是加分資料
        print(f"[警告] 當沖資格/處置股資料抓取失敗: {e}")
        return cur


TICKS_CACHE_FILE = os.path.join(DATA_DIR, "ticks_today.json")   # 逐筆內外盤累積(只放盤中迴圈那台機器上,不進 repo)
FLOW_BUDGET_SECONDS = 25


def load_flow(run_time, codes):
    """推薦標的的買賣力道:逐筆內外盤(每輪只補抓新的逐筆)+ 五檔委買委賣失衡(即時訂閱)。
    回傳 {代號: {"flow": sjquote.flow_metrics(), "book": 五檔}};沒有永豐回傳 {}。"""
    if sjquote is None or not codes:
        return {}
    today = run_time.strftime("%Y-%m-%d")
    m = (run_time - _day_start(run_time)).total_seconds() / 60
    cache = load_json_safe(TICKS_CACHE_FILE, {}) or {}
    if cache.get("date") != today:
        cache = {"date": today, "codes": {}}
    # 09:03 前(含開盤前)略過逐筆。這段永豐逾時最密,一輪會拖過 60 秒,排程上的下一分鐘就被吃掉。
    if m < 3:
        print("[永豐] 09:03 前略過逐筆,避免開盤逾時吃掉下一輪")
    else:
        try:
            sjquote.tick_flow(codes, today, cache["codes"], run_time.strftime("%H:%M:%S"), budget=FLOW_BUDGET_SECONDS)
            write_json_atomic(TICKS_CACHE_FILE, cache, separators=(",", ":"))
        except Exception as e:  # noqa: BLE001
            print(f"[警告] 逐筆內外盤失敗: {type(e).__name__}: {str(e)[:120]}")
    try:
        books = sjquote.watch_books(codes)
    except Exception as e:  # noqa: BLE001
        print(f"[警告] 五檔訂閱失敗: {type(e).__name__}: {str(e)[:120]}")
        books = {}
    now_min = 9 * 60 + m
    out = {}
    for c in codes:
        f = sjquote.flow_metrics(cache["codes"].get(c), now_min)
        if f or books.get(c):
            out[c] = {"flow": f, "book": books.get(c)}
    return out


MARKET_FLAGS_FILE = os.path.join(DATA_DIR, "trade_flags_market.json")


def load_market_flags(run_time, codes):
    """全市場的處置/注意/不可當沖(一天抓一次,只存有限制的股票,檔案才不會太大)。
    回傳 {代號: flags};名單裡沒有的代號 = 可以現股當沖、沒有其他限制。"""
    today = run_time.strftime("%Y-%m-%d")
    cur = load_json_safe(MARKET_FLAGS_FILE, {}) or {}
    if cur.get("date") == today and (not any(v == "fail" for v in (cur.get("status") or {}).values())
                                     or run_time.isoformat() < (cur.get("retry_at") or "")):
        return cur.get("flags") or {}
    try:
        import tradeflags
        new = tradeflags.fetch_flags(sorted(codes), today)
        new["flags"] = {c: f for c, f in new["flags"].items() if f != {"daytrade": True}}
        if any(v == "fail" for v in new["status"].values()):
            new["retry_at"] = (run_time + timedelta(minutes=30)).isoformat()
        write_json_atomic(MARKET_FLAGS_FILE, new, separators=(",", ":"))
        return new["flags"]
    except Exception as e:  # noqa: BLE001
        print(f"[警告] 全市場交易限制抓取失敗: {e}")
        return cur.get("flags") or {}


def start_side_fetches(run_time):
    """新聞和交易限制丟到背景抓,和永豐 1 分K 同時進行,用到之前才等結果。
    證交所/櫃買常慢到幾十秒,排在前面會把整輪 50 秒的永豐截止吃光(12/18 09:25 那輪 1 分K 0/74 檔)。
    回傳 (新聞, 自選股限制, 全市場限制);全市場名單今天還沒抓齊時第三個是 None,照舊等名單好了再抓。"""
    def fetch_news():
        import news
        return news.update_news(list(WATCHLIST_NAMES), run_time, load_json_safe, write_json_atomic)

    uni = load_json_safe(UNIVERSE_FILE, {}) or {}
    uni_ready = uni.get("date") == run_time.strftime("%Y-%m-%d") and len(uni.get("ok") or {}) == len(UNIVERSE_SOURCES)
    ex = ThreadPoolExecutor(max_workers=3)
    flags = ex.submit(load_trade_flags, run_time)

    def fetch_market_flags():
        flags.exception()      # 兩份名單抓同一批網址,排隊抓;同時打容易被證交所/櫃買擋
        return load_market_flags(run_time, list(uni["stocks"]))

    futs = (ex.submit(fetch_news), flags, ex.submit(fetch_market_flags) if uni_ready else None)
    ex.shutdown(wait=False)
    return futs


def warmup(run_time):
    """開盤前(08:40~09:00)先把一天只抓一次的資料抓好:日K、交易限制、全市場名單。
    不然全擠在 09:00 第一輪(11/9~11/11 那輪 70~145 秒,後面一兩輪被跳過,第一份雷達 09:04 才出來)。"""
    if not 8 * 60 + 40 <= run_time.hour * 60 + run_time.minute < 9 * 60:
        return
    t0 = time.time()
    for name, fn in (("日K", lambda: refresh_official_bars(run_time)), ("交易限制", lambda: load_trade_flags(run_time)),
                     ("全市場名單與限制", lambda: load_market_flags(run_time, list(load_universe(run_time, [])[0] or {})))):
        try:
            fn()
        except Exception as e:  # noqa: BLE001  暖身失敗沒關係,開盤那輪照舊會抓
            print(f"[暖身] {name} 失敗: {type(e).__name__}: {str(e)[:100]}")
    if time.time() - t0 > 2:
        print(f"[暖身] 開盤前預抓 {time.time() - t0:.1f} 秒")


def main():
    diag.reset()
    run_time = taipei_now()
    laps, lap_t = [], [time.time()]

    def lap(name):       # 分段計時:一輪超過 40 秒才印,查得出慢在哪
        laps.append(f"{name} {time.time() - lap_t[0]:.0f}")
        lap_t[0] = time.time()

    index_codes = [c for c, _ in INDICES]
    stock_codes = [f"TWS:{code}:STOCK" for code in WATCHLIST_NAMES]
    all_rows = fetch_quotes(index_codes + stock_codes)
    lap("報價")

    indices_out = [row_to_quote(all_rows.get(code), code, name) for code, name in INDICES]

    # 非交易日/尚未開盤判斷:用報價自己的最新成交時間(台股指數+自選股),不是今天就整輪略過。
    # 不寫歷史、不覆蓋 intraday_latest.json(假日打開網頁看到的就是上一個交易日的資料)。
    ts_list = []
    for code in ("TWS:TSE01:INDEX", "TWS:OTC01:INDEX", *stock_codes):
        row = all_rows.get(code)
        if row and row.get("200007"):
            ts_list.append(row["200007"])
    if ts_list:
        session_date = datetime.fromtimestamp(max(ts_list), TAIPEI).strftime("%Y-%m-%d")
        if session_date != run_time.strftime("%Y-%m-%d"):
            print(f"[略過] 報價時間是 {session_date},今天 {run_time.strftime('%Y-%m-%d')} 還沒有新成交(休市或尚未開盤),這一輪不更新")
            warmup(run_time)
            return
        lag = quote_lag(run_time, max(ts_list))
        if lag > QUOTE_LAG_MAX:
            # 用停住的價格算出來的推薦,進場價早就不在了;不更新,網頁會自己顯示「延遲 N 分」
            print(f"[略過] 報價停在 {lag:.0f} 秒前,這一輪不更新、不新增推薦")
            return
        for code in stock_codes:
            if is_stale_day(all_rows.get(code), session_date):
                all_rows.pop(code)
    else:
        diag.warn("報價沒有時間戳,無法判斷是否為交易日,照常處理")

    news_job, flags_job, market_flags_job = start_side_fetches(run_time)
    watchlist_out = [row_to_quote(all_rows.get(f"TWS:{code}:STOCK"), code, name) for code, name in WATCHLIST_NAMES.items()]
    for q in indices_out:
        q.pop("amount_raw", None)
    try:
        amount_unit = normalize_amounts(watchlist_out)
    except Exception as e:  # noqa: BLE001  成交金額只用在資金流向,失敗就退回量×價
        diag.warn(f"成交金額換算失敗: {e}")
        amount_unit = None
        for q in watchlist_out:
            q.pop("amount_raw", None)

    # CDP壓力/支撐(用前一個交易日的高低收算)+ 量能倍率 + 壓力支撐多日趨勢,
    # 三個都是從同一份滾動歷史(data/daily_bars.json)算出來的,取代原本誤用今日漲跌停當壓力支撐的寫法
    prev_bars, history_days = update_daily_bars(run_time, watchlist_out)
    try:
        official = refresh_official_bars(run_time)
    except Exception as e:  # noqa: BLE001  日K是加分資料,出任何狀況都不能影響即時報價
        diag.warn(f"正式日K更新失敗,改用舊記錄: {e}")
        official = {}
    touch_summary = build_levels(watchlist_out, prev_bars, history_days, official, run_time.strftime("%Y-%m-%d"))
    lap("日K")
    for q in watchlist_out:
        q["flags"] = q["news"] = None      # 背景還在抓,交易小組要用之前才填

    # 資料實際代表的時間(取台股報價裡最新的時間戳;指數報價偶爾會停在幾分鐘前),跟程式執行時間分開揭露。
    # 不算美股指數與台指期:它們收盤/夜盤時間比台股晚,週末或收盤後會讓「報價時間」看起來比實際新。
    data_ts = None
    for q in [x for x in indices_out if x["code"] in TW_TIME_CODES] + watchlist_out:
        if q.get("ts") and (data_ts is None or q["ts"] > data_ts):
            data_ts = q["ts"]
    data_as_of = (
        datetime.fromtimestamp(data_ts, TAIPEI).isoformat()
        if data_ts else None
    )

    try:
        opening_out, opening_state = compute_opening_alerts(run_time, watchlist_out, official)
    except Exception as e:  # noqa: BLE001  開盤爆量是加分功能,不能影響報價
        diag.warn(f"開盤爆量偵測失敗: {e}")
        opening_out, opening_state = None, None

    result = {
        "checked_at": run_time.isoformat(),
        "opening_alerts": opening_out,
        "focus_stats": None,
        "focus_first": None,
        "signal_stats": None,
        "market_signal_stats": None,
        "groups": GROUP_OF,
        "data_as_of": data_as_of,
        "check_frequency_note": "開盤期間每約2分鐘由GitHub Actions抓一次(永豐為主、鉅亨備援),非逐秒即時報價",
        "official_bars_status": (official or {}).get("status"),
        "touch_summary": touch_summary if touch_summary and touch_summary.get("stocks") else None,
        "market_regime": (touch_summary or {}).get("regime_today"),
        "indices": indices_out,
        "watchlist_quotes": watchlist_out,
        "trade_flags": None,
        "news_status": None,
    }

    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        update_history(run_time, indices_out, watchlist_out, opening_state)
        record_focus(run_time, watchlist_out, ((touch_summary or {}).get("regime_today") or {}).get("label"))
        process_end_of_day(run_time)
        result["focus_stats"] = focus_stats()
        result["focus_first"] = focus_first(run_time)
        record_signals(run_time, watchlist_out, ((touch_summary or {}).get("regime_today") or {}).get("label"))
        result["signal_stats"] = signal_stats()
        result["market_signal_stats"] = market_signal_stats()
    except Exception as e:  # noqa: BLE001  成績單/量能曲線是加分功能,不能影響報價
        diag.warn(f"歷史/成績單/量能曲線處理失敗: {e}")
    try:
        import overnight
        overnight.record_outcome(run_time, watchlist_out, GROUP_OF)
    except Exception as e:  # noqa: BLE001  隔夜風向驗證是加分功能
        diag.warn(f"隔夜風向驗證記錄失敗: {e}")
    try:
        k5 = load_k5(run_time, [c for c in WATCHLIST_NAMES if not c.startswith("00")])   # 永豐 1 分K → 真實 5 分K(和回測同一套)
        result["bias"] = compute_bias(run_time, indices_out, watchlist_out, official, k5)
    except Exception as e:  # noqa: BLE001  多空判斷是加分功能,不能影響報價
        diag.warn(f"多空判斷失敗: {e}")
        k5 = None
    lap("多空與1分K")
    trade_flags = flags_job.result()
    result["trade_flags"] = {k: trade_flags.get(k) for k in ("date", "fetched_at", "daytrade_list_date", "status", "note")}
    for q in watchlist_out:
        q["flags"] = (trade_flags.get("flags") or {}).get(q["code"])
    # 新聞分析員:公開資訊觀測站重大訊息,每 15 分鐘最多抓一次,累積最近 7 天(news.py)
    try:
        news_data = news_job.result()
        import news
        for q in watchlist_out:
            q["news"] = news.recent_for(news_data, q["code"], run_time.strftime("%Y-%m-%d")) or None
        result["news_status"] = {k: news_data.get(k) for k in ("updated", "status", "source")} if news_data else None
    except Exception as e:  # noqa: BLE001  消息是加分資料
        diag.warn(f"重大訊息抓取失敗: {e}")
    lap("等新聞與限制")
    try:
        import team         # 交易小組六個觀測員:每輪的結果記進 data/team/今天.json
        vwaps = {q["code"]: _vwap_of(q.get("amt"), q.get("volume")) for q in watchlist_out}
        orb_today = (load_json_safe(HISTORY_FILE, {}) or {}).get("orb") or {}
        for q in watchlist_out:                                   # 開盤區間給交易計畫當停損參考
            q["orb"] = orb_today.get(q["code"])
        _mood, cands = team.candidates(result, vwaps)
        for code, x in load_flow(run_time, [q["code"] for q, _t in cands]).items():   # 買賣力道給機會掃描員參考
            q = next(q for q in watchlist_out if q["code"] == code)
            q["flow"], q["book"] = x.get("flow"), x.get("book")
        day = team.record(run_time, result, k5, vwaps)
        if day:
            result["team"] = {"as_of": day["as_of"], "picks": len(day["picks"]), "mood": (day.get("mood_now") or {}).get("score")}
    except Exception as e:  # noqa: BLE001  觀測員紀錄是加分功能
        diag.warn(f"交易小組紀錄失敗: {e}")
    result["amount_unit"] = amount_unit
    try:
        if lab is not None:
            result["lab_summary"] = lab.load_summary()
    except Exception as e:  # noqa: BLE001
        diag.warn(f"讀取策略驗證結果失敗: {e}")
    write_json_atomic(OUT_FILE, result, separators=(",", ":"))
    lap("自選股")
    try:
        dump_fields(all_rows, run_time)
        scan_market(run_time, set(WATCHLIST_NAMES), ((touch_summary or {}).get("regime_today") or {}).get("label"))
        close_market(run_time)
    except Exception as e:  # noqa: BLE001  試跑功能,任何錯誤都不能影響主流程
        diag.warn(f"全市場掃描/欄位樣本失敗: {e}")
    try:
        live = scan_live(run_time, set(WATCHLIST_NAMES))   # 每輪全市場爆量榜(永豐)
    except Exception as e:  # noqa: BLE001
        diag.warn(f"每輪全市場掃描失敗: {e}")
        live = None
    lap("全市場掃描")
    try:
        import market        # 全市場雷達:全部股票打多空分數、市場統計、做多/做空推薦與每日紀錄
        if live:
            market.run(run_time, live, indices_out, set(WATCHLIST_NAMES), lambda codes: load_k5(run_time, codes),
                       lambda codes: market_flags_job.result() if market_flags_job else load_market_flags(run_time, codes), lambda codes: load_flow(run_time, codes))
    except Exception as e:  # noqa: BLE001  全市場雷達是加分功能
        diag.warn(f"全市場雷達失敗: {type(e).__name__}: {e}")
    lap("雷達")
    if sum(int(x.rsplit(" ", 1)[1]) for x in laps) > 40:
        print("[慢] 這一輪分段秒數:" + "、".join(laps))
    end_of_day_extras(run_time, indices_out, watchlist_out, (touch_summary or {}).get("regime_today"))

    result["runtime"] = diag.snapshot()
    write_json_atomic(OUT_FILE, result, separators=(",", ":"))
    if health is not None:
        try:
            health.run(run_time)
        except Exception as e:  # noqa: BLE001
            diag.warn(f"健康檢查失敗: {e}")

    # 放最後、不丟背景:前面的結果都存好了,官方來源也不會被同時打,而且一定在 loop.py 提交 data/ 之前寫完
    try:
        import news
        news.update_live(run_time, load_json_safe, write_json_atomic)
    except Exception as e:  # noqa: BLE001  只給網頁看的加分資料
        print(f"[警告] 即時重大訊息: {type(e).__name__}")

    n_quote = sum(1 for q in watchlist_out if q.get("last") is not None)
    print(f"[完成] {run_time:%Y-%m-%d %H:%M} 報價 {n_quote}/{len(watchlist_out)} 檔,日K {result['official_bars_status']}")


if __name__ == "__main__":
    main()
