# 爆量雷達(tw-signal-scanner)給 Claude 的地圖

阿文的台股當沖輔助網站,GitHub Pages:https://wayne5171508-sudo.github.io/tw-signal-scanner/
回覆一律繁體中文、不用破折號。只推薦不下單,絕對不要寫自動下單。

## 先讀這裡,不要整包掃
- 檔案很大(intraday.py 12 萬字、classic.html 21 萬字、index.html 7 萬字):用 grep 找函式再局部讀,不要整檔 Read。
- 每支 .py 第一行 docstring 就是用途;README.md 有完整功能說明,需要時再看。
- data/ 是機器人產生的資料,不要整個讀;只讀需要的那一檔。

## 主要流程
- 盤中:intraday.yml 叫 loop.py 常駐(永豐只登入一次),每輪 intraday.py → bias.py 多空分數、market.py 全市場約 650 檔、team.py 六個觀測員、sjquote.py 永豐報價。結果 data/intraday_latest.json、data/market_radar.json。
- 盤前:overnight.yml(隔夜風向)、tradeflags.py(當沖限制)。
- 收盤後:bear.yml 15:30(證交所當天資料約 15:15 後才齊;bear_signals.py 利空回測 → daytrade_lab.py 當沖規則回測,1 分K 存 data-archive 分支);scan.yml 18:20 籌碼掃描(scan.py → data/日期.json、latest.json);sj_backfill.yml 永豐 1 分K 回補;watchdog.yml 補跑漏掉的排程;pages.yml 發布網站(repo 的 Pages 設定要是 build_type=workflow;盤中由 loop.py 每輪叫,新增會存 data/ 的工作要加進它的 workflow_run 名單);pages_retry.yml 發布失敗自動重跑(最多 3 次)。
- 模擬帳戶(papertrade.py,每天收盤後):對照組、規則組、嚴格組(STRICT_START 起只往前跑,中途不改參數,滿 120 天才下結論;不可拿往回試算的損益調規則)。loss_review.py 在虧損日自動歸類原因並累計,只列「待驗證」的調整,不自動改規則。
- 全市場名單(market.py shortlist):先濾掉金融股、停損超過 2.5% 或設在漲跌停外的、1 張超過 90 萬的,再取前 15 檔(SELECT_FROM 起)。阿文的定義:一天當沖額度 90 萬、測試資金 10 萬是最多能虧的錢(不是買股票的錢)、停損用股價趴數不用固定金額;news.py update_live 每 5 分鐘抓即時重大訊息到 data/news_live.json,只給首頁擋單,不餵觀測員。
- 我看好這檔(index.html callBtns/settleCall):阿文在手機按看多/看空,存 localStorage dt_calls,收盤後用下一根 5 分K 開盤價結算,算法要和 market.py plan_exit + slip_net 一致(tests/test_calls.py 會比對)。K 棒來自 data/market_k5/(market.py save_k5,收盤時存上榜股),不可改放 bars5m/bars5m_top,那兩個會被模擬帳戶讀進去。滿 30 筆且 20 天才列勝率。他貼「看好紀錄 {…}」就把那段 JSON 整份存成 data/calls_backup.json(覆蓋舊的,先確認筆數沒變少)推上 GitHub。
- 首頁美股(index.html loadUS/viewUS):21:00 到隔天 08:45 自動顯示,平常可手動切;只給下一個交易日的台股參考。報價由瀏覽器直接問鉅亨網(允許跨網域),沒有排程、不存檔,不可餵觀測員或模擬帳戶。風向門檻要和 overnight.py classify 一致(tests/test_us.py 會比對)。US_GROUPS 族群對應是人工分的、沒驗證。阿文之後想買賣美股,那要另外驗證規則,台股的停損、成本、模擬帳戶不能直接套。
- 策略研究在 research/(規則事前登記、沒過就停、結果全登);結果 data/research.json 顯示在「規則驗證」頁。
- 網頁:index.html 是首頁 AI 版(阿文主要看,快狠準);首頁和 #brain 全螢幕的「量子腦」是 Ring(WebGL,無外部套件):一團=一個產業、一點=一檔、顏色=產業平均漲跌,外圈=今天大盤走勢;火和閃電也照資料(漲橘紅、跌綠,漲跌越大越旺),藍色電漿和青紫光環只是骨架;火、閃電、光環各自編譯,失敗就只少那一層;火隔一格更新一次省電;方向是旋轉矩陣,任何方向都能轉,放手 2.5 秒後自動轉正(強在上弱在下是資料意義);模擬帳戶用同一顆(一團=一天、一點=一筆),首頁美股也用(一團=一個族群,核心=風向)。介面原則(阿文嫌之前 AI 感太重):只有球會發光,其他全部霧面黑灰;不加玻璃、光暈、切角、漸層、膠囊按鈕、圖示方塊;按鈕只用白和灰,紅綠黃只給漲跌和警示;數字用系統內建的 DIN Alternate,不下載字型(pages.yml 只發布三個 html 和 data/);手機面板貼齊螢幕兩邊。不可加沒有資料根據的讀數。classic.html 經典版細部分析;ai.html 只是轉址。

## 規則與坑
- 改程式前先 git pull --rebase:盤中機器人每 2~3 分鐘推 data/。
- 盤中改 sjquote.py / loop.py 要隔天迴圈重開才生效。
- repo 是公開的:workflow log 一定要遮身分證與帳號。永豐金鑰在 GitHub Secrets(SJ_API_KEY、SJ_SECRET_KEY)。
- 手續費 2.8 折、沒有 20 元下限、無條件捨去;當沖稅 0.15%;來回成本約 0.23%。
- 阿文報交易(做多/做空 代號、時間、買價、賣價、張數)就用 python journal.py add 記。data/journal.json 是真實損益,只留在主資料夾,不進公開 repo;記完跑 sh ../tools/backup.sh 備份到私人 repo。他貼「記交易 …」開頭的文字(網頁「記一筆」複製來的)就整段給 python journal.py text "…"。
- 測試:python -m pytest -q tests(push 時 tests.yml 也會自動跑)。
